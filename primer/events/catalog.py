"""The closed catalog of non-CRUD action event types; the recorder rejects any other, and a test pins each site."""

from __future__ import annotations

from primer.events.registry import known_event_kinds

ACTION_EVENT_TYPES: frozenset[str] = frozenset({
    "session.invoked",
    "session.steered",
    "session.messaged",
    "session.replied",
    "session.parked",
    "session.gate_opened",
    "session.resumed",
    "session.ended",
    "session.turn_failed",
    "collection.document_pushed",
    "collection.document_deleted",
    "approval.requested",
    "approval.decided",
    "trigger.fired",
    "trigger.delivery_failed",
    "mcp.tool_called",
    "tool.called",
    "turn.started",
    "llm.called",
    "run.history_edited",
    "graph.node_entered",
    "graph.node_exited",
    "session.wake",
    "workspace.file_changed",
    "workspace.exec_started",
    "workspace.exec_exited",
    "canvas.updated",
    "canvas.event",
    "wait.changed",
})

_CRUD_VERBS = ("created", "updated", "deleted")


def is_known_event_type(event_type: str) -> bool:
    """Whether ``event_type`` is in the action catalog or is a CRUD
    type of a registered kind."""
    if event_type in ACTION_EVENT_TYPES:
        return True
    kind, dot, verb = event_type.rpartition(".")
    if not dot or verb not in _CRUD_VERBS:
        return False
    return kind in known_event_kinds()


__all__ = ["ACTION_EVENT_TYPES", "is_known_event_type"]
