"""The to-do lists of a workspace: where they are and how large one may be before it is not sent whole."""

from __future__ import annotations

from primer.workspace.state_helpers import validate_session_id

#: The list everyone in the workspace shares.
WORKSPACE_TODO_PATH = "workspace.todo"
#: A list larger than this is reported with no text.
MAX_TODO_BYTES = 262_144


def session_todo_path(session_id: str) -> str:
    """The list only this session changes. The id is checked first, so it names no path outside ``todos/``."""
    validate_session_id(session_id)
    return f"todos/{session_id}.todo"
