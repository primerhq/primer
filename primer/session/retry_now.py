"""Asking a turn that waits to retry, for a model, its workspace or the database, for its next try now."""

from __future__ import annotations

from typing import Any

from primer.model.workspace_session import WorkspaceSession


async def ask_to_retry_now(sessions: Any, session: WorkspaceSession) -> WorkspaceSession:
    """End the wait of the turn of ``session``; the row as it is then. A session that waits for no retry is left alone.
    The turn reads the request off its row within seconds, wherever it runs (``primer.session.dispatch``).
    """
    if session.agent_phase != "retrying":
        return session
    return await sessions.patch_if(session.id, {"retry_at": None}, where={"agent_phase": ["retrying"]}) or session


__all__ = ["ask_to_retry_now"]
