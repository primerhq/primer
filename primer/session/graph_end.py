"""The record that ends a graph run. An executor's stream ends with the End node's output, with no ``done`` or
``error``, and node terminals sit inside the window, so the WRITERS add one.

Session dispatch writes it on a clean completion (:func:`graph_end_for`), the resume coordinators before ending a
resumed graph (:func:`graph_end_record`). Not every path does; an ``invocation_divider`` closes a window still open
(:mod:`primer.session.terminals`). It is a node-less ``done`` with ``payload.graph_end``, ``stop_reason`` ``stop`` when
the graph ended ``completed`` and ``error`` when not, with no usage and not a model call.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from primer.model.workspace_session import SessionMessageKind, SessionMessageRecord

GRAPH_ENDED = "graph_ended"
GRAPH_FAILED = "graph_failed"


def graph_end_record(*, failed: bool, ended_reason: str | None = None) -> SessionMessageRecord:
    """The node-less ``done`` that ends a graph run; ``failed`` says whether the graph ended anything but ``completed``,
    ``ended_reason`` how (the executor's, or the row's).
    """
    payload: dict[str, Any] = {
        "stop_reason": "error" if failed else "stop",
        "raw_reason": GRAPH_FAILED if failed else GRAPH_ENDED,
        "graph_end": True,
    }
    if ended_reason:
        payload["ended_reason"] = ended_reason
    return SessionMessageRecord(seq=1, kind=SessionMessageKind.DONE, payload=payload, created_at=datetime.now(timezone.utc))        # seq is overwritten by the writer's counter


def graph_end_for(last_done_reason: str | None, executor: Any) -> SessionMessageRecord | None:
    """The end record of a graph run whose stream ended cleanly, or ``None`` for any other turn.

    ``last_done_reason`` is what the executor reports (:attr:`primer.graph.base.GraphExecutor.last_done_reason`):
    ``"graph_ended"`` or ``"graph_failed"`` for a graph, something else (or nothing) for an agent. The executor's own
    ended reason (``completed``, ``failed``, ``max_iterations``...) rides along when it can be read off the executor or
    the turn driver that wraps it.
    """
    if last_done_reason not in (GRAPH_ENDED, GRAPH_FAILED):
        return None
    inner = getattr(executor, "_executor", executor)
    reason = getattr(inner, "_last_ended_reason", None)
    return graph_end_record(failed=last_done_reason == GRAPH_FAILED, ended_reason=reason if isinstance(reason, str) else None)


def graph_failure_code(executor: Any) -> str | None:
    """The code of what failed the graph, read off the executor or the turn driver that wraps it; ``None`` when nothing did."""
    code = getattr(getattr(executor, "_executor", executor), "_last_ended_detail", None)
    return code if isinstance(code, str) else None


__all__ = ["GRAPH_ENDED", "GRAPH_FAILED", "graph_end_for", "graph_end_record", "graph_failure_code"]
