"""The type-only StateRepo contract of the local and sandbox repos, verified by
``tests/workspace/test_state_repo_conformance.py``.
"""

from __future__ import annotations

import typing
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from primer.model.workspace_session import (
    AgentBinding,
    SessionInfo,
    WaitingState,
)
from primer.model.workspace import CommitInfo, Op


@runtime_checkable
class StateRepo(Protocol):
    """A workspace state repository; a method a backend cannot do may raise ``NotImplementedError`` (sandbox commit
    diffs need runtime 1.6).

    :class:`StatingStateRepo` and :class:`AppendingStateRepo` are optional: callers probe with ``getattr``.
    """

    async def initialize(self) -> None:
        """Open / initialise the repo. Idempotent."""
        ...

    async def create_session(
        self,
        session_info: SessionInfo,
        agent_binding: AgentBinding,
    ) -> str:
        """Allocate the session slot and return the SHA of the attach commit."""
        ...

    async def commit(
        self,
        session_id: str,
        *,
        summary: str,
        op: Op,
        tool: str | None = None,
        call_id: str | None = None,
        files: dict[str, str | bytes] | None = None,
        delete_files: list[str] | None = None,
    ) -> str:
        """Stage files under ``sessions/<session_id>/``, commit with trailers, return the SHA."""
        ...

    async def commit_arbitrary(
        self,
        *,
        summary: str,
        files: dict[str, str | bytes] | None = None,
        delete_files: list[str] | None = None,
        trailers: dict[str, str] | None = None,
    ) -> str:
        """Commit files relative to ``.state/`` and return the SHA."""
        ...

    async def history(
        self,
        *,
        session_id: str | None = None,
        agent_id: str | None = None,
        limit: int = 100,
        with_files: bool = False,
    ) -> list[CommitInfo]:
        """Commits, newest first; ``with_files`` adds per-file deltas, ``None`` meaning unknown, never zero."""
        ...

    async def show_commit(self, sha: str) -> dict:
        """The diff of one commit; may raise ``NotImplementedError`` (sandbox runtimes before 1.6)."""
        ...

    async def load_session_info(self, session_id: str) -> SessionInfo | None:
        """Read sessions/<session_id>/session.json if present."""
        ...

    async def load_agent_binding(self, session_id: str) -> AgentBinding | None:
        """Read sessions/<session_id>/agent.json if present."""
        ...

    async def load_waiting_state(self, session_id: str) -> WaitingState | None:
        """Read sessions/<session_id>/waiting.json if present; None when absent."""
        ...

    async def read_state_file(self, path: str) -> bytes | None:
        """The bytes of a file under ``.state/``, or ``None`` if absent."""
        ...


@runtime_checkable
class StatingStateRepo(Protocol):
    """OPTIONAL cheap "did this file change"; callers ``getattr(repo, "stat_state_file", None)`` and else read the
    file.
    """

    async def stat_state_file(self, path: str) -> tuple[int, int] | None:
        """``(size, mtime_ns)`` of a file relative to the .state/ repo root, or None when it is absent."""
        ...


@runtime_checkable
class ListingStateRepo(Protocol):
    """OPTIONAL directory listing of ``.state/``; callers probe ``list_state_dir`` and else try the segment names in
    order.
    """

    async def list_state_dir(self, path: str) -> list[str]:
        """The file names directly under ``path`` (relative to the .state/ repo root); an absent directory lists nothing."""
        ...


@dataclass(frozen=True)
class LogRewrite:
    """A whole-file write of the log's active segment: ``existing + new``, or only ``new`` to the next one once it
    passed the rotation size.

    A ``ConflictError`` answers a stale ``active_name`` (rotated since it was read under the messages lock).
    """

    active_name: str
    existing: bytes
    new: bytes


@runtime_checkable
class AppendingStateRepo(Protocol):
    """OPTIONAL: ``commit`` also takes ``appends={relative path: bytes}``; callers check ``supports_append`` first, else
    commit whole files.
    """

    supports_append: bool

    async def commit(
        self,
        session_id: str,
        *,
        summary: str,
        op: Op,
        tool: str | None = None,
        call_id: str | None = None,
        files: dict[str, str | bytes] | None = None,
        delete_files: list[str] | None = None,
        appends: dict[str, bytes] | None = None,
        log_rewrite: LogRewrite | None = None,
    ) -> str:
        """:meth:`StateRepo.commit` plus appends; ``messages.jsonl`` (or a ``log_rewrite``) names the session log,
        rotated past ``session_log_segment_bytes``.
        """
        ...


__all__ = ["AppendingStateRepo", "ListingStateRepo", "StateRepo", "StatingStateRepo"]
