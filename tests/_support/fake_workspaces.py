"""Workspace and record writer fakes."""

from __future__ import annotations

from typing import Any


class AppendingFilesWorkspace:
    state_path = ".state"

    def __init__(self) -> None:
        self._files: dict[str, bytes] = {}

    def write(self, path: str, content: str) -> None:
        self._files[path] = content.encode("utf-8")

    def read(self, path: str) -> str:
        return self._files.get(path, b"").decode("utf-8")

    async def read_file(self, path: str) -> bytes:
        if path not in self._files:
            from primer.model.except_ import NotFoundError

            raise NotFoundError(f"{path!r} not found")
        return self._files[path]

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        path = f"{self.state_path}/sessions/{session_id}/messages.jsonl"
        self._files[path] = self._files.get(path, b"") + line


class FilesWorkspace:
    state_path = ".state"

    def __init__(self) -> None:
        self._files: dict[str, bytes] = {}

    def write(self, path: str, content: str) -> None:
        self._files[path] = content.encode("utf-8")

    async def read_file(self, path: str) -> bytes:
        if path not in self._files:
            from primer.model.except_ import NotFoundError
            raise NotFoundError(f"{path!r} not found")
        return self._files[path]


class NoopWorkspace:
    """Live-workspace stub: start_session is a no-op (the channel flow only
    needs the on-disk slot allocation call to succeed, not to persist).

    Also satisfies primer.session.persistence.WorkspaceIO (5e4f8c39):
    start_workspace_session now writes the initial USER_INPUT record via
    a WorkspaceMessageWriter against this same live_workspace object at
    session-CREATE time (not just first-turn time), so append_message_line
    must exist too - a no-op, matching start_session's own "not to
    persist" contract."""

    async def start_session(
        self, binding: Any, *, id: str,
        instructions: Any = None, parent_session_id: Any = None, name: Any = None,
    ) -> None:
        return None

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        return None

    async def append_state_line(
        self, workspace_id: str, relative_path: str, line: bytes,
    ) -> None:
        return None


class RacingWorkspace:
    """Workspace IO whose first append lets a concurrent Cancel + steer commit
    (as another API process would): the record writer reads the row before the
    append and must not write those fields back to their old values (GR-5)."""

    def __init__(self, sessions, sid):
        self._sessions, self._sid, self.raced = sessions, sid, False

    async def append_message_line(self, session_id, line):
        if not self.raced:
            self.raced = True
            await self._sessions.patch_if(
                self._sid,
                {"cancel_requested": True, "turn_status": "claimable", "last_seq": 50},
                where={"workspace_id": ["ws-1"]},
            )


class LineRecordingIO:
    def __init__(self):
        self.lines: list[bytes] = []

    async def append_message_line(self, session_id, line):
        self.lines.append(line)


class RecordingWriter:
    def __init__(self) -> None:
        self.records: list = []

    async def append(self, rec) -> int:
        self.records.append(rec)
        return len(self.records)


class OneWorkspaceRegistry:
    def __init__(self, workspace) -> None:
        self._workspace = workspace

    async def get_workspace(self, workspace_id):
        return self._workspace

    async def get_workspace_row(self, workspace_id):
        return None


class MetadataSession:
    def __init__(self, workspace_id: str, metadata: dict[str, Any]) -> None:
        self.workspace_id = workspace_id
        self.metadata = metadata
