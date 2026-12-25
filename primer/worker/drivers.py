"""Streaming-executor turn adapters for the worker pool: they drain an executor's ``invoke`` stream inside an awaitable.

Re-exported from ``primer.worker.pool`` so existing importers keep resolving ``primer.worker.pool._TurnDriver`` and
``._GraphTurnDriver``.
"""

from __future__ import annotations


class _TurnDriver:
    """Adapter that drains a streaming executor inside an awaitable ``invoke`` and surfaces its
    :attr:`last_done_reason`.
    """

    def __init__(self, executor) -> None:
        self._executor = executor

    @property
    def last_done_reason(self) -> str | None:
        return getattr(self._executor, "last_done_reason", None)

    @property
    def last_continuations(self) -> int:
        # The turn-continuation steps the turn spent (primer/agent/loop.py's gate): the
        # post-turn writer reads it the way it reads ``last_done_reason``, so a driver
        # that swallows the stream still surfaces the count.
        return getattr(self._executor, "last_continuations", 0)

    @property
    def session(self):
        # Pass-through to support tests / introspection that want the
        # underlying :class:`AgentSession`.
        return getattr(self._executor, "session", None)

    async def invoke(self, messages, *, response_format=None) -> None:
        """Drain the executor's stream to completion.

        Events are intentionally discarded here -- streaming-tap
        subscribers attached via :meth:`_BaseAgentExecutor.subscribe`
        still receive them via the executor's own fan-out.
        """
        async for _ev in self._executor.invoke(
            messages, response_format=response_format
        ):
            pass


class _GraphTurnDriver:
    """Adapter for :class:`primer.graph.workspace_executor.WorkspaceGraphExecutor`.

    ``response_format`` is discarded (each agent node has its own). The whole graph runs in one ``invoke()``, so
    ``last_done_reason`` is a sentinel the worker reads as ENDED: ``"graph_ended"``, or ``"graph_failed"`` when the
    executor's ``_last_ended_reason`` says anything else, because the event stream cannot tell success from failure.
    """

    def __init__(self, executor) -> None:
        self._executor = executor

    @property
    def last_done_reason(self) -> str:
        outcome = getattr(self._executor, "_last_ended_reason", None)
        if outcome is not None and outcome != "completed":
            return "graph_failed"
        return "graph_ended"

    @property
    def session(self):
        # Graphs have no single AgentSession; expose None so the pool's introspection callers see a consistent shape.
        return getattr(self._executor, "_workspace_session", None)

    async def invoke(self, messages, *, response_format=None) -> None:
        """Drain the graph executor's stream to completion, discarding ``response_format`` (accepted for
        :class:`_TurnDriver`'s signature).
        """
        async for _ev in self._executor.invoke(messages):
            pass
