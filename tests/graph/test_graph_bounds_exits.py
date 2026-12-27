"""Graph bounds and small exits.

* subgraph nodes nest deeper than 8, and a state folder name too long for the filesystem is shortened.
* a fan-out has no width limit, a wide superstep never has more node tasks alive than ``max_parallel_nodes``, and a
  commit for very many node turns says how many instead of naming each.
* a node the resume settles gets its per-node completed / failed turn-log record.
* closing ``WorkspaceGraphExecutor.invoke`` closes the base generator at once (the node tasks are cancelled before
  ``aclose`` returns).
* a run closed or cancelled mid-flight is saved ENDED/cancelled, not left RUNNING.
* a Stop reaches a node that emits nothing more, inside a child graph too, and ends a graph that only calls itself.
* an agent or subgraph node whose input template fails ends the run with ``ended_detail="template_error"``.
* a map over an empty list gives its target an empty aggregator.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path

import pytest

from primer.agent.call_scope import current_interrupt
from primer.graph.base import _GraphEndOutputEvent, _GraphErrorEvent
from primer.graph.executor import GraphExecutor
from primer.graph.workspace_executor import WorkspaceGraphExecutor, _node_turn_trailer
from primer.model.chat import Done, TextDelta, ToolResultPart
from primer.model.graph import (
    FanOutSpec,
    Graph,
    GraphNodeMessage,
    GraphThread,
    _AgentNodeRef,
    _BeginNode,
    _EndNode,
    _FanInNode,
    _FanOutNode,
    _GraphNodeRef,
    _StaticEdge,
    _ToolCallNode,
)
from primer.model.workspace_session import SessionStatus
from primer.model.yield_ import Yielded, YieldToWorker
from primer.observability.turn_log_writer import TurnLogWriter
from tests.graph.test_max_iterations import _FakeLLM, _agent, _model
from tests.graph.test_toolcall_dispatch import _InMemoryStorage
from tests.graph.test_workspace_executor import _RecordingHolder, _make_state_repo

OBJ = {"type": "object"}


async def _no_agent(agent_id: str):
    raise KeyError(agent_id)


async def _no_llm(agent):
    raise NotImplementedError


def _executor(graph, threads, msgs, tid, *, dispatcher=None, max_parallel_nodes=16, graph_resolver=None, llm=None):
    async def agent_resolver(agent_id):
        return _agent(agent_id)

    async def llm_resolver(agent):
        return (llm, _model())

    return GraphExecutor(
        graph=graph,
        agent_resolver=agent_resolver if llm is not None else _no_agent,  # type: ignore[arg-type]
        llm_resolver=llm_resolver if llm is not None else _no_llm,  # type: ignore[arg-type]
        thread_storage=threads, message_storage=msgs, graph_thread_id=tid,  # type: ignore[arg-type]
        tool_dispatcher=dispatcher,  # type: ignore[arg-type]
        max_parallel_nodes=max_parallel_nodes, graph_resolver=graph_resolver,
    )


async def _run(graph, **kw):
    threads, msgs = _InMemoryStorage(GraphThread), _InMemoryStorage(GraphNodeMessage)
    thread = await GraphExecutor.open_thread(graph=graph, thread_storage=threads)  # type: ignore[arg-type]
    ex = _executor(graph, threads, msgs, thread.id, **kw)
    events = [e async for e in ex.invoke([])]
    return ex, events, await threads.get(thread.id)


async def _echo(node, arguments, bypass_approval=False):
    return ToolResultPart(id="x", output=node.id)


# ---- subgraph recursion depth --------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_subgraphs_nest_deeper_than_eight(tmp_path: Path):
    levels = 12  # the node id makes the deepest state folder names longer than a file name may be

    def _level(n: int) -> Graph:
        inner = [_GraphNodeRef(id="a-subgraph-node-with-a-long-id", graph_id=f"g-{n + 1}")] if n < levels else []
        path = ["begin", *(node.id for node in inner), "end"]
        return Graph(
            id=f"g-{n}", description="one level", nodes=[_BeginNode(id="begin"), *inner, _EndNode(id="end")],
            edges=[_StaticEdge(from_node=a, to_node=b) for a, b in zip(path, path[1:])],
        )

    async def graph_resolver(gid: str) -> Graph:
        return _level(int(gid.removeprefix("g-")))

    repo = await _make_state_repo(tmp_path)
    ex = WorkspaceGraphExecutor(
        graph=_level(0), agent_resolver=_no_agent, llm_resolver=_no_llm,  # type: ignore[arg-type]
        state_repo=repo, graph_session_id="gsid", graph_resolver=graph_resolver,
    )
    [_ async for _ in ex.invoke([])]

    st = await ex.load_state()
    assert (st["status"], st["ended_reason"]) == ("ended", "completed")
    folders = [p.name for p in (tmp_path / ".state" / "graphs").iterdir()]
    assert len(folders) == levels + 1 and max(len(name) for name in folders) <= 200, folders


# ---- fan-out width and tasks alive -----------------------------------------------------------------------


def _broadcast_graph(count: int) -> Graph:
    return Graph(
        id="g-bc", description="begin -> t0 -> broadcast -> t",
        nodes=[
            _BeginNode(id="begin"),
            _ToolCallNode(id="t0", tool_id="x__t0", arguments={}),
            _FanOutNode(id="fo", specs=[FanOutSpec(kind="broadcast", target_node_id="t", count=count)]),
            _ToolCallNode(id="t", tool_id="x__t", arguments={}),
        ],
        edges=[_StaticEdge(from_node="begin", to_node="t0"), _StaticEdge(from_node="t0", to_node="fo")],
    )


def _map_graph() -> Graph:
    return Graph(
        id="g-map", description="begin -> plan -> map -> t",
        nodes=[
            _BeginNode(id="begin"),
            _ToolCallNode(id="plan", tool_id="x__plan", arguments={}, output_schema=OBJ),
            _FanOutNode(id="fo", specs=[FanOutSpec(kind="map", target_node_id="t", source_node_id="plan", source_path="items")]),
            _ToolCallNode(id="t", tool_id="x__t", arguments={}),
        ],
        edges=[_StaticEdge(from_node="begin", to_node="plan"), _StaticEdge(from_node="plan", to_node="fo")],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("graph", [_broadcast_graph(1001), _map_graph()], ids=["broadcast", "map"])
async def test_a_fan_out_of_more_than_a_thousand_copies_runs_them_all(graph):
    calls = []

    async def dispatcher(node, arguments):
        calls.append(node.id)
        return ToolResultPart(id="x", output=json.dumps({"items": list(range(1001))}))

    _, _, thread = await _run(graph, dispatcher=dispatcher)

    assert thread.ended_reason == "completed"
    assert calls.count("t") == 1001


def test_a_commit_for_very_many_node_turns_says_how_many():
    assert _node_turn_trailer(["a#1", "b#1"]) == "a#1,b#1"
    assert _node_turn_trailer([f"worker[{i}]#1" for i in range(10_000)]) == "10000 node turns"


@pytest.mark.asyncio
async def test_a_wide_superstep_never_has_more_node_tasks_alive_than_the_bound():
    alive: dict[str, list[int]] = {"t0": [], "t": []}

    async def dispatcher(node, arguments):
        alive[node.id].append(len(asyncio.all_tasks()))
        await asyncio.sleep(0)
        return ToolResultPart(id="x", output="ok")

    _, _, thread = await _run(_broadcast_graph(50), dispatcher=dispatcher, max_parallel_nodes=2)

    assert thread.ended_reason == "completed"
    assert len(alive["t"]) == 50
    baseline = alive["t0"][0]          # tasks alive while one node runs (the test's own and that node's)
    # at most max_parallel_nodes node tasks, plus the one task that starts them, in place of the single node
    assert max(alive["t"]) - baseline <= 2, (baseline, max(alive["t"]))


# ---- AG-L11a: turn-log records of resumed nodes --------------------------------------------------


def _gated_graph() -> Graph:
    return Graph(
        id="g-gated", description="begin -> t (gated) -> end",
        nodes=[_BeginNode(id="begin"), _ToolCallNode(id="t", tool_id="x__t", arguments={}), _EndNode(id="end", output_template="ok")],
        edges=[_StaticEdge(from_node="begin", to_node="t"), _StaticEdge(from_node="t", to_node="end")],
    )


class _CaptureWriter(TurnLogWriter):
    """Shared across the parked and the resumed executor (a storage writer's seq restarts per process, a deferred concern of its own)."""

    def __init__(self, sink: list, node_id: str) -> None:
        self._sink, self._node_id = sink, node_id

    async def append(self, event) -> int:
        self._sink.append((self._node_id, event))
        return len(self._sink)

    async def aclose(self) -> None:
        pass


async def _park_and_resume(resume_dispatcher):
    graph = _gated_graph()
    threads, msgs = _InMemoryStorage(GraphThread), _InMemoryStorage(GraphNodeMessage)
    sink: list = []
    thread = await GraphExecutor.open_thread(graph=graph, thread_storage=threads)  # type: ignore[arg-type]

    async def gate(node, arguments):
        raise YieldToWorker(Yielded(tool_name="_approval", event_key="tool_approval:sid:tc-1"), tool_call_id="tc-1")

    ex1 = _executor(graph, threads, msgs, thread.id, dispatcher=gate)
    ex1._turn_log_factory = lambda nid: _CaptureWriter(sink, nid)
    with pytest.raises(YieldToWorker) as parked:
        async for _ in ex1.invoke([]):
            pass
    ex2 = _executor(graph, threads, msgs, thread.id, dispatcher=resume_dispatcher)
    ex2._turn_log_factory = lambda nid: _CaptureWriter(sink, nid)
    [_ async for _ in ex2.resume_from_checkpoint(parked.value.graph_checkpoint)]
    return [ev for nid, ev in sink if nid == "t"]


@pytest.mark.asyncio
async def test_a_resumed_node_gets_its_completed_record():
    events = await _park_and_resume(_echo)

    assert [type(e).__name__ for e in events] == ["TurnLogStarted", "TurnLogCompleted"]
    assert events[1].node_id == "t"


@pytest.mark.asyncio
async def test_a_resumed_node_that_fails_gets_its_failed_record():
    async def boom(node, arguments, bypass_approval=False):
        raise RuntimeError("tool broke")

    events = await _park_and_resume(boom)

    assert [type(e).__name__ for e in events] == ["TurnLogStarted", "TurnLogFailed"]
    assert "tool broke" in (events[1].error.detail or "")
    assert events[1].error.extensions == {"ended_detail": "tool_execution_failed"}


# ---- AG-L11b / AG-L11c: closing and cancelling a run ---------------------------------------------


class _BlockingLLM:
    """Streams one delta, then waits until cancelled; records the cancellation."""

    def __init__(self) -> None:
        self.cancelled = False
        self.blocked = asyncio.Event()

    async def list_models(self):
        return ["m"]

    def stream(self, **kwargs):
        return self._impl()

    async def _impl(self):
        yield TextDelta(text="working", index=0)
        self.blocked.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


def _agent_graph() -> Graph:
    return Graph(
        id="g-block", description="begin -> a (blocks) -> end",
        nodes=[_BeginNode(id="begin"), _AgentNodeRef(id="a", agent_id="x"), _EndNode(id="end")],
        edges=[_StaticEdge(from_node="begin", to_node="a"), _StaticEdge(from_node="a", to_node="end")],
    )


async def _close_mid_run(tmp_path: Path, **holder):
    """Start a workspace run whose agent node blocks, take events up to the node's first delta, then close the stream."""
    llm = _BlockingLLM()

    async def agent_resolver(agent_id):
        return _agent(agent_id)

    async def llm_resolver(agent):
        return (llm, _model())

    repo = await _make_state_repo(tmp_path)
    ex = WorkspaceGraphExecutor(
        graph=_agent_graph(), agent_resolver=agent_resolver, llm_resolver=llm_resolver,  # type: ignore[arg-type]
        state_repo=repo, graph_session_id="gsid-close", **holder,
    )
    gen = ex.invoke([])

    async def first_delta():
        async for ev in gen:
            if getattr(getattr(ev, "extended", None), "inner_type", None) == "text_delta":
                return

    await asyncio.wait_for(first_delta(), timeout=10)
    await gen.aclose()
    return ex, llm


@pytest.mark.asyncio
async def test_closing_the_workspace_invoke_closes_the_run_at_once(tmp_path: Path):
    _, llm = await _close_mid_run(tmp_path)

    assert llm.cancelled, "the node task was not cancelled by aclose"


@pytest.mark.asyncio
async def test_a_closed_run_is_saved_ended_cancelled(tmp_path: Path):
    ex, _ = await _close_mid_run(tmp_path)

    st = await ex.load_state()
    assert (st["status"], st["ended_reason"]) == ("ended", "cancelled")


@pytest.mark.asyncio
async def test_a_closed_run_leaves_the_session_holder_to_the_sessions_cancel_exit(tmp_path: Path):
    holder = _RecordingHolder()
    await _close_mid_run(tmp_path, workspace_session=holder, owns_session_lifecycle=True)

    assert holder.status_calls == [], "a Stop rests the session WAITING; the graph's cancelled save must not end its holder"


@pytest.mark.asyncio
async def test_a_cancelled_run_is_saved_ended_cancelled():
    started = asyncio.Event()

    async def dispatcher(node, arguments):
        started.set()
        await asyncio.Event().wait()

    graph = _gated_graph()
    threads, msgs = _InMemoryStorage(GraphThread), _InMemoryStorage(GraphNodeMessage)
    thread = await GraphExecutor.open_thread(graph=graph, thread_storage=threads)  # type: ignore[arg-type]
    ex = _executor(graph, threads, msgs, thread.id, dispatcher=dispatcher)

    async def consume():
        async for _ in ex.invoke([]):
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(started.wait(), timeout=10)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    t = await threads.get(thread.id)
    assert (t.status, t.ended_reason) == (SessionStatus.ENDED, "cancelled")


def _parent_of_the_agent_graph() -> Graph:
    return Graph(
        id="g-parent-block", description="begin -> sub (blocks) -> end",
        nodes=[_BeginNode(id="begin"), _GraphNodeRef(id="sub", graph_id="g-block"), _EndNode(id="end")],
        edges=[_StaticEdge(from_node="begin", to_node="sub"), _StaticEdge(from_node="sub", to_node="end")],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("graph", [_agent_graph(), _gated_graph(), _parent_of_the_agent_graph()], ids=["agent node", "tool_call node", "child graph"])
async def test_a_stop_ends_a_run_whose_node_emits_nothing_more(graph):
    """No event comes to stop between, so the Stop has to reach what the node waits on."""
    llm, stop = _BlockingLLM(), asyncio.Event()

    async def dispatcher(node, arguments):
        assert current_interrupt() is stop          # what a node calls can stop itself
        llm.blocked.set()
        await asyncio.Event().wait()

    async def graph_resolver(gid):
        return _agent_graph()

    threads, msgs = _InMemoryStorage(GraphThread), _InMemoryStorage(GraphNodeMessage)
    thread = await GraphExecutor.open_thread(graph=graph, thread_storage=threads)  # type: ignore[arg-type]
    ex = _executor(graph, threads, msgs, thread.id, dispatcher=dispatcher, graph_resolver=graph_resolver, llm=llm)
    ex.bind_interrupt_event(stop)

    async def consume():
        async for _ in ex.invoke([]):
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(llm.blocked.wait(), timeout=10)
    stop.set()
    await asyncio.wait_for(task, timeout=10)

    t = await threads.get(thread.id)
    assert (t.status, t.ended_reason, ex.was_interrupted) == (SessionStatus.ENDED, "cancelled", True)


@pytest.mark.asyncio
async def test_a_stop_ends_a_graph_that_only_calls_itself():
    """No node of it waits for anything, so each nested run has to look at the Stop itself."""
    graph = Graph(
        id="g-self", description="begin -> itself -> end",
        nodes=[_BeginNode(id="begin"), _GraphNodeRef(id="again", graph_id="g-self"), _EndNode(id="end")],
        edges=[_StaticEdge(from_node="begin", to_node="again"), _StaticEdge(from_node="again", to_node="end")],
    )
    stop, levels = asyncio.Event(), 0

    async def graph_resolver(gid):
        nonlocal levels
        levels += 1
        if levels == 5:
            stop.set()
        if levels > 5:
            raise RuntimeError("a run started after the Stop")
        return graph

    threads, msgs = _InMemoryStorage(GraphThread), _InMemoryStorage(GraphNodeMessage)
    thread = await GraphExecutor.open_thread(graph=graph, thread_storage=threads)  # type: ignore[arg-type]
    ex = _executor(graph, threads, msgs, thread.id, graph_resolver=graph_resolver)
    ex.bind_interrupt_event(stop)
    async with asyncio.timeout(10):
        [_ async for _ in ex.invoke([])]

    t = await threads.get(thread.id)
    assert (levels, t.status, t.ended_reason, ex.was_interrupted) == (5, SessionStatus.ENDED, "cancelled", True)


# ---- AG-L11d: input-template errors --------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_agent_input_template_error_carries_template_error():
    graph = Graph(
        id="g-tpl", description="begin -> a with a broken template",
        nodes=[_BeginNode(id="begin"), _AgentNodeRef(id="a", agent_id="x", input_template="{{ nodes.missing.text }}"), _EndNode(id="end")],
        edges=[_StaticEdge(from_node="begin", to_node="a"), _StaticEdge(from_node="a", to_node="end")],
    )
    llm = _FakeLLM(scripts=[[TextDelta(text="hi", index=0), Done(stop_reason="stop", raw_reason="stop")]])

    _, events, thread = await _run(graph, llm=llm)

    assert (thread.ended_reason, thread.ended_detail) == ("failed", "template_error")
    assert [(e.code, e.node_id) for e in events if isinstance(e, _GraphErrorEvent)] == [("template_error", "a")]
    assert llm.calls == []


@pytest.mark.asyncio
async def test_a_subgraph_input_template_error_carries_template_error():
    child = Graph(id="g-child", description="begin -> end", nodes=[_BeginNode(id="begin"), _EndNode(id="end")],
                  edges=[_StaticEdge(from_node="begin", to_node="end")])
    graph = Graph(
        id="g-parent", description="begin -> sub with a broken template",
        nodes=[_BeginNode(id="begin"), _GraphNodeRef(id="sub", graph_id="g-child", input_template="{{ nodes.missing.text }}"), _EndNode(id="end")],
        edges=[_StaticEdge(from_node="begin", to_node="sub"), _StaticEdge(from_node="sub", to_node="end")],
    )

    async def graph_resolver(gid):
        return child

    _, _, thread = await _run(graph, graph_resolver=graph_resolver)

    assert (thread.ended_reason, thread.ended_detail) == ("failed", "template_error")


# ---- AG-L11e: a map over an empty list --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_map_over_an_empty_list_walks_on_with_an_empty_aggregator():
    graph = Graph(
        id="g-empty-map", description="plan -> map -> t -> fan-in -> end",
        nodes=[
            _BeginNode(id="begin"),
            _ToolCallNode(id="plan", tool_id="x__plan", arguments={}, output_schema=OBJ),
            _FanOutNode(id="fo", specs=[FanOutSpec(kind="map", target_node_id="t", source_node_id="plan", source_path="items")]),
            _ToolCallNode(id="t", tool_id="x__t", arguments={}),
            _FanInNode(id="fi", aggregate_template="{{ nodes.t | length }} items"),
            _EndNode(id="end", output_template="{{ nodes.fi.text }}"),
        ],
        edges=[
            _StaticEdge(from_node="begin", to_node="plan"),
            _StaticEdge(from_node="plan", to_node="fo"),
            _StaticEdge(from_node="t", to_node="fi"),
            _StaticEdge(from_node="fi", to_node="end"),
        ],
    )
    calls = []

    async def dispatcher(node, arguments):
        calls.append(node.id)
        return ToolResultPart(id="p", output=json.dumps({"items": []}))

    ex, events, thread = await _run(graph, dispatcher=dispatcher)

    assert [e.text for e in events if isinstance(e, _GraphEndOutputEvent)] == ["0 items"]
    assert thread.ended_reason == "completed"
    assert calls == ["plan"], "the target itself never runs"
    assert ex._context.nodes["t"] == []
