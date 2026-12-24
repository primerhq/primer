"""A file read on one worker may be written on another.

The read-before-write memory is a volatile set on the AgentSession, which does
not survive a worker switch. ``was_read`` falls back to the session's durable
log (the ``tool_call``/``tool_result`` records), so a second AgentSession on the
same folder, built fresh as a job or another turn would be, still sees a file
the first one read.
"""

from __future__ import annotations

import asyncio
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

from primer.model.except_ import ConflictError
from primer.model.workspace_session import AgentBinding, SessionMessageKind, SessionMessageRecord
import primer.workspace as _workspace_pkg  # noqa: F401
from primer.workspace.local.cache import LocalTruncationStore as TruncationStore
from primer.workspace.local.state import LocalStateRepo as StateRepo
from primer.workspace.segments import set_segment_bytes_default
from primer.workspace.session import AgentSession
from primer.workspace.tool import ToolCallContext
from primer.workspace.local.tools import Read, ReadArgs, Write, WriteArgs

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="git CLI not available on PATH (AgentSession needs it)",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _record(seq: int, kind: SessionMessageKind, payload: dict) -> SessionMessageRecord:
    return SessionMessageRecord(seq=seq, kind=kind, payload=payload, created_at=_now())


async def _append_lines(repo: StateRepo, session_id: str, records: list[SessionMessageRecord]) -> None:
    """Append the records' JSON lines to the session log through the repo."""
    blob = b"".join(r.model_dump_json().encode() + b"\n" for r in records)
    await repo.commit(session_id, summary="log", op="message", appends={"messages.jsonl": blob})


@pytest.fixture

async def two_sessions(tmp_path: Path):

    """Two AgentSession handles over ONE state repo and ONE folder: the first

    reads, the second (fresh, as a job or another turn would be) writes.

    """

    root = tmp_path / "ws"

    root.mkdir()

    repo = StateRepo(tmp_path / ".state", workspace_id="ws-1")

    await repo.initialize()

    cache = TruncationStore(tmp_path / ".tmp")

    binding = AgentBinding(agent_id="agent-foo", agent_name="Agent")

    first = await AgentSession.start(

        session_id="sess-1", workspace_id="ws-1", agent_binding=binding,

        state_repo=repo, truncation_store=cache,

    )

    # A second handle over the same slot, built fresh: its read set is empty.

    info = await first.info()

    second = AgentSession(

        session_info=info,

        agent_binding=binding,

        state_repo=repo,

        truncation_store=cache,

    )

    return root, repo, first, second
def _ctx_for(session: AgentSession) -> ToolCallContext:

    context = ToolCallContext(

        workspace_id="ws-1", session_id="sess-1", agent_id="agent-foo",

        call_id="c-1", abort=asyncio.Event(), session=session,

    )

    return context
class TestReadMemoryAcrossWorkers:
    async def test_read_on_one_worker_may_be_written_on_another(
        self, two_sessions
    ) -> None:
        root, repo, first, second = two_sessions
        (root / "a.txt").write_text("old")
        ctx = _ctx_for(first)
        await Read(root).execute(ReadArgs(path="a.txt"), ctx)
        # The second session has an empty read set; it must still allow the write.
        result = ctx.session = second
        result = await Write(root).execute(WriteArgs(path="a.txt", content="new"), ctx)
        assert result.is_error is False
        assert (root / "a.txt").read_text() == "new"

    async def test_a_file_never_read_is_refused(self, two_sessions) -> None:
        root, repo, first, second = two_sessions
        (root / "b.txt").write_text("old")
        with pytest.raises(ConflictError):
            ctx = _ctx_for(first)
        ctx.session = second
        with pytest.raises(ConflictError):
            await Write(root).execute(WriteArgs(path="b.txt", content="new"), ctx)

    async def test_a_read_that_ended_with_an_error_does_not_count(self, two_sessions) -> None:
        root, repo, first, second = two_sessions
        (root / "c.txt").write_text("old")
        # A read call whose result is an error: the write must still be refused.
        await _append_lines(repo, "sess-1", [
            _record(1, SessionMessageKind.TOOL_CALL, {"id": "call-1", "name": "workspace__read", "arguments": {"path": "c.txt"}}),
            _record(2, SessionMessageKind.TOOL_RESULT, {"call_id": "call-1", "error": True, "output": "nope"}),
        ])
        with pytest.raises(ConflictError):
            ctx = _ctx_for(first)
        ctx.session = second
        with pytest.raises(ConflictError):
            await Write(root).execute(WriteArgs(path="c.txt", content="new"), ctx)

    async def test_two_spellings_of_one_path_count_as_one(self, two_sessions) -> None:
        root, repo, first, second = two_sessions
        (root / "d.txt").write_text("old")
        # The read record uses "./d.txt"; the write asks for "d.txt".
        await _append_lines(repo, "sess-1", [
            _record(1, SessionMessageKind.TOOL_CALL, {"id": "call-1", "name": "workspace__read", "arguments": {"path": "./d.txt"}}),
            _record(2, SessionMessageKind.TOOL_RESULT, {"call_id": "call-1", "error": False, "output": "ok"}),
        ])
        result = ctx = _ctx_for(first)
        ctx.session = second
        result = await Write(root).execute(WriteArgs(path="d.txt", content="new"), ctx)
        assert result.is_error is False

    async def test_a_read_before_a_compaction_still_counts(self, two_sessions) -> None:
        root, repo, first, second = two_sessions
        (root / "e.txt").write_text("old")
        # A read record, then a compaction marker, then the write. The marker
        # replaces the history but the raw records stay in the log.
        await _append_lines(repo, "sess-1", [
            _record(1, SessionMessageKind.TOOL_CALL, {"id": "call-1", "name": "workspace__read", "arguments": {"path": "e.txt"}}),
            _record(2, SessionMessageKind.TOOL_RESULT, {"call_id": "call-1", "error": False, "output": "ok"}),
            _record(3, SessionMessageKind.COMPACTION_MARKER, {"summary": "folded", "kept": []}),
        ])
        result = ctx = _ctx_for(first)
        ctx.session = second
        result = await Write(root).execute(WriteArgs(path="e.txt", content="new"), ctx)
        assert result.is_error is False

    async def test_a_call_in_one_segment_and_its_result_in_the_next_count(
        self, two_sessions, monkeypatch
    ) -> None:
        root, repo, first, second = two_sessions
        (root / "f.txt").write_text("old")
        # Rotate after the first record so the call and its result land in
        # different segments.
        monkeypatch.setenv("PRIMER_SESSION_LOG_SEGMENT_BYTES", "10")
        set_segment_bytes_default(10)
        try:
            await _append_lines(repo, "sess-1", [
                _record(1, SessionMessageKind.TOOL_CALL, {"id": "call-1", "name": "workspace__read", "arguments": {"path": "f.txt"}}),
            ])
            await _append_lines(repo, "sess-1", [
                _record(2, SessionMessageKind.TOOL_RESULT, {"call_id": "call-1", "error": False, "output": "ok"}),
            ])
            result = ctx = _ctx_for(first)
            ctx.session = second
            result = await Write(root).execute(WriteArgs(path="f.txt", content="new"), ctx)
            assert result.is_error is False
        finally:
            set_segment_bytes_default(None)
