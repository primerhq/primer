"""Ambient fan-out-instance-qualified node identity of the current task.

A node's dispatch (approval gate, event tagging) runs many frames below the loop that knows WHICH instance runs
(``worker[0]`` vs ``worker``), so a contextvar carries the id, not a parameter through ``run_agent_turn`` and
``ToolExecutionManager.execute``. ``asyncio.create_task`` copies the context, so concurrent siblings never see each
other's ``.set()``. Set per node turn (``_NodeDispatchMixin._stream_node`` and the resume loop); read by the approval
event_key and ``_wrap_event`` to tell siblings with one raw tool_call_id apart. ``None`` means no ambient identity: use
the base id.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterator
from contextlib import contextmanager

_NODE_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "primer_graph_node_instance_id", default=None,
)


class _Entered:
    """What :func:`set_current_graph_node_id` changed, for :func:`reset_current_graph_node_id` to put back."""

    __slots__ = ("node", "toolcall")

    def __init__(self, node: contextvars.Token, toolcall: contextvars.Token) -> None:
        self.node = node
        self.toolcall = toolcall


def set_current_graph_node_id(node_id: str | None) -> _Entered:
    """Publish the instance-qualified node id for the current task.

    Entering a graph node also HIDES a ToolCall dispatch identity above it: a delegated run belongs to the innermost
    node, as with a graph that a ToolCall node's tool runs in-process. Leaving restores it.
    """
    return _Entered(_NODE_ID.set(node_id), _TOOLCALL.set(None))


def reset_current_graph_node_id(entered: _Entered) -> None:
    _TOOLCALL.reset(entered.toolcall)
    _NODE_ID.reset(entered.node)


def current_graph_node_id() -> str | None:
    """The ambient graph node instance id, if one is active on this task."""
    return _NODE_ID.get()


@contextmanager
def as_graph_node(node_id: str | None) -> Iterator[None]:
    """Run the block as node ``node_id`` (``None``: no node), for a call made outside the node's own task."""
    entered = set_current_graph_node_id(node_id)
    try:
        yield
    finally:
        reset_current_graph_node_id(entered)


# The same for a ToolCall NODE's dispatch, SEPARATE from ``_NODE_ID`` on purpose: ``_NODE_ID`` is folded into the
# approval event_key, but the channel inbox rebuilds a ToolCall node's key WITHOUT a node scope
# (``_matching_event_keys``), so publishing it here would break a gated ToolCall node's approval. Only
# ``_dispatch_toolcall`` (the row's call id becomes the ToolCallPart's) and ``run_subagent``'s stamp (read FIRST: the
# innermost node wins) read it, so a delegated run nests under the node's call.
_TOOLCALL: contextvars.ContextVar[tuple[str, str] | None] = contextvars.ContextVar(
    "primer_graph_toolcall_node_call", default=None,
)


def set_current_toolcall(node_id: str, call_id: str) -> contextvars.Token:
    """Publish (fan-out-instance-qualified node id, tool call id) for a ToolCall node's dispatch on the current task."""
    return _TOOLCALL.set((node_id, call_id))


def reset_current_toolcall(token: contextvars.Token) -> None:
    _TOOLCALL.reset(token)


def current_toolcall_id() -> str | None:
    """The id of the call the ToolCall node being dispatched wrote its row under, if one is active on this task."""
    active = _TOOLCALL.get()
    return active[1] if active is not None else None


def current_toolcall_node_id() -> str | None:
    """The node instance id of the ToolCall node being dispatched, if one is active on this task."""
    active = _TOOLCALL.get()
    return active[0] if active is not None else None


class NodeRun:
    """One execution of one graph node; ``key`` identifies the runs it starts: ``<executor run id>/<node instance
    id>@<iteration>``.

    A node runs at most once per superstep and a resumed superstep re-runs at the iteration it was cut at, so a reclaim
    gets the same key and any other execution a different one. A child graph derives its run identity from it (a
    ``graph`` node's child: the key; an ``invoke_graph`` call: the key plus the call's position), never from a
    provider's tool call id alone.
    """

    __slots__ = ("key", "_calls")

    def __init__(self, key: str) -> None:
        self.key = key
        self._calls = 0

    def next_call_run_id(self) -> str:
        """The run identity of the next ``invoke_graph`` child this node execution starts."""
        self._calls += 1
        return f"{self.key}/invoke#{self._calls}"


_NODE_RUN: contextvars.ContextVar[NodeRun | None] = contextvars.ContextVar(
    "primer_graph_node_run", default=None,
)


def enter_node_run(key: str) -> None:
    """Publish the node execution ``key`` for the current task. Called first thing in a node's own task, whose context dies with it."""
    _NODE_RUN.set(NodeRun(key))


def current_node_run() -> NodeRun | None:
    """The graph node execution this task runs inside, or None outside a graph node."""
    return _NODE_RUN.get()


__all__ = [
    "NodeRun",
    "as_graph_node",
    "current_node_run",
    "enter_node_run",
    "current_graph_node_id",
    "current_toolcall_id",
    "current_toolcall_node_id",
    "reset_current_graph_node_id",
    "reset_current_toolcall",
    "set_current_graph_node_id",
    "set_current_toolcall",
]
