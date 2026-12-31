"""An app whose sessions start and take messages without a workspace on disk and without a worker."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI

from tests.session._peer_fakes import FakeEngine, FakeRegistry, FakeScheduler, FakeWorkspace


class RunWorkspace(FakeWorkspace):
    """A workspace that also starts sessions and reads back what was written to them."""

    async def start_session(self, binding: Any, *, id: str, instructions: str | None = None, **_: Any) -> None:
        self.slot(id)

    def read_lines(self, session_id: str) -> list[bytes]:
        return [line for chunk in self.lines.get(session_id, []) for line in chunk.splitlines()]


class RunRegistry(FakeRegistry):
    def workspace(self, workspace_id: str) -> RunWorkspace:
        return self.workspaces.setdefault(workspace_id, RunWorkspace())   # type: ignore[return-value]


class RunScheduler(FakeScheduler):
    async def signal_cancel(self, session_id: str) -> None:
        """A cancel is on the row; nothing runs here that has to hear of it."""


def let_sessions_start(app: FastAPI) -> RunRegistry:
    """Give ``app`` what a session's start needs. Nothing runs them: a test sets on the row how far one is."""
    registry = RunRegistry()
    app.state.workspace_registry = registry
    app.state.scheduler, app.state.claim_engine = RunScheduler(), FakeEngine()
    return registry


__all__ = ["RunRegistry", "RunWorkspace", "let_sessions_start"]
