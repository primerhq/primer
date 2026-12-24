"""A file read on one worker may be written on another.

The read-before-write memory is a volatile set on the AgentSession, which does
not survive a worker switch. ``was_read`` falls back to the session's durable
log (the ``tool_call``/``tool_result`` records the executor writes), so a
second AgentSession on the same folder, built fresh as a job or another turn
would be, still sees a file the first one read.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

from primer.model.except_ import ConflictError
from primer.model.workspace_session import AgentBinding, SessionMessageKind, SessionMessageRecord
import primer.workspace as _workspace_pkg  # noqa: F401
from primer.workspace.local.cache import LocalTruncationStore as TruncationStore
from primer.workspace.local.state import LocalStateRepo as StateRepo
from primer.workspace.segments import SessionLog, StateRepoSource, set_segment_bytes_default
from primer.workspace.session import AgentSession
from primer.workspace.tool import ToolCallContext
from primer.workspace.local.tools import Write, WriteArgs

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None,
    reason="git CLI not available on PATH (AgentSession needs it)",
)

#: The scoped name the executor stores for a workspace read, as in a
#: ``tool_call`` record's ``name`` (``primer.session.persistence`` tool_names).
READ_NAME = "workspace__read"
CALL_TOOL_NAME = "system__call_tool"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _record(seq: int, kind: SessionMessageKind, payload: dict) -> SessionMessageRecord:
    return SessionMessageRecord(seq=seq, kind=kind, payload=payload, created_at=_now())


def _read_call(seq: int, call_id: str, path: str, name: str = READ_NAME) -> SessionMessageRecord:
    return _record(seq, SessionMessageKind.TOOL_CALL, {"id": call_id, "name": name, "arguments": {"path": path}})


def _read_result(seq: int, call_id: str, *, error: bool = False) -> SessionMessageRecord:
    return _record(seq, SessionMessageKind.TOOL_RESULT, {"call_id": call_id, "error": error, "output": "ok"})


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
        session_info=info, agent_binding=binding,
        state_repo=repo, truncation_store=cache,
    )
    return root, repo, first, second


def _ctx(session: AgentSession) -> ToolCallContext:
    return ToolCallContext(
        workspace_id="ws-1", session_id=session.session_id, agent_id="agent-foo",
        call_id="c-1", abort=asyncio.Event(), session=session,
    )


def _write(root: Path, path: str, ctx: ToolCallContext) -> "object":
    return Write(root).execute(WriteArgs(path=path, content="new"), ctx)


class TestReadMemoryAcrossWorkers:
    @pytest.mark.parametrize(
        "records, expect_write",
        [
            pytest.param([_read_call(1, "c1", "f.txt"), _read_result(2, "c1")], True, id="read-counts"),
            pytest.param([], False, id="never-read-refused"),
            pytest.param([_read_call(1, "c1", "f.txt"), _read_result(2, "c1", error=True)], False, id="error-result-does-not-count"),
            pytest.param([_read_call(1, "c1", "./f.txt"), _read_result(2, "c1")], True, id="dot-prefix-counts-as-one"),
            pytest.param(
                [_read_call(1, "c1", "f.txt"), _read_result(2, "c1"),
                 _record(3, SessionMessageKind.COMPACTION_MARKER, {"summary": "folded", "kept": []})],
                True, id="read-before-compaction-counts",
            ),
            pytest.param(
                [_read_call(1, "c1", "f.txt", name=CALL_TOOL_NAME),
                 _record(2, SessionMessageKind.TOOL_CALL, {"id": "c2", "name": CALL_TOOL_NAME,
                           "arguments": {"tool": READ_NAME, "arguments": {"path": "f.txt"}}}),
                 _read_result(3, "c2")],
                True, id="wrapped-call-tool-counts",
            ),
            pytest.param(
                [_read_call(1, "c1", "f.txt", name="github__read"), _read_result(2, "c1")],
                False, id="other-toolset-read-refused",
            ),
            pytest.param(
                [_record(1, SessionMessageKind.TOOL_CALL, {"id": "c1", "name": CALL_TOOL_NAME,
                           "arguments": {"tool": "github__read", "arguments": {"path": "f.txt"}}}),
                 _read_result(2, "c1")],
                False, id="other-toolset-read-wrapped-refused",
            ),
        ],
    )
    async def test_write_follows_the_log(self, two_sessions, records, expect_write) -> None:
        root, repo, first, second = two_sessions
        (root / "f.txt").write_text("old")
        await _append_lines(repo, "sess-1", records)
        ctx = _ctx(second)
        if expect_write:
            result = await _write(root, "f.txt", ctx)
            assert result.is_error is False
            assert (root / "f.txt").read_text() == "new"
        else:
            with pytest.raises(ConflictError):
                await _write(root, "f.txt", ctx)

    async def test_a_line_that_is_not_an_object_is_skipped(self, two_sessions) -> None:
        root, repo, first, second = two_sessions
        (root / "i.txt").write_text("old")
        # A valid JSON line that is not an object (a list) and a plain text line
        # come first; they must not crash the scan, and the real records after
        # them must count. No earlier append, so a scan that stopped at the bad
        # lines would find nothing and the write would be refused.
        blob = (
            b"[]\nnot json\n"
            + _record(3, SessionMessageKind.TOOL_CALL, {"id": "c9", "name": READ_NAME, "arguments": {"path": "i.txt"}}).model_dump_json().encode()
            + b"\n"
            + _record(4, SessionMessageKind.TOOL_RESULT, {"call_id": "c9", "error": False, "output": "ok"}).model_dump_json().encode()
            + b"\n"
        )
        await repo.commit("sess-1", summary="log", op="message", appends={"messages.jsonl": blob})
        result = await _write(root, "i.txt", _ctx(second))
        assert result.is_error is False

    async def test_result_in_a_newer_segment_than_its_call(self, two_sessions) -> None:
        root, repo, first, second = two_sessions
        (root / "g.txt").write_text("old")
        # The call and the result land in different segments, with an
        # unrelated segment in between; the scan must still pair them.
        set_segment_bytes_default(10)
        try:
            await _append_lines(repo, "sess-1", [_read_call(1, "c1", "g.txt")])
            await _append_lines(repo, "sess-1", [_record(2, SessionMessageKind.USER_INPUT, {"text": "unrelated"})])
            await _append_lines(repo, "sess-1", [_read_result(3, "c1")])
            log = SessionLog(StateRepoSource(repo), "sessions/sess-1")
            segments = await log.segments()
            assert len(segments) == 3
            result = await _write(root, "g.txt", _ctx(second))
            assert result.is_error is False
        finally:
            set_segment_bytes_default(None)

    async def test_an_unreadable_log_is_refused_with_a_warning(self, two_sessions, monkeypatch, caplog) -> None:
        root, repo, first, second = two_sessions
        (root / "h.txt").write_text("old")
        # The log must hold a segment first, or there is nothing to read and no
        # warning: the scan only reaches the read that fails when a segment exists.
        await _append_lines(repo, "sess-1", [_read_call(1, "c1", "h.txt")])

        async def boom(*args, **kwargs):
            raise OSError("log unreadable")

        monkeypatch.setattr(StateRepo, "read_state_file", boom)
        # Write RAISES ConflictError on a read-before-write refusal; it returns no result.
        with caplog.at_level(logging.WARNING), pytest.raises(ConflictError):
            await _write(root, "h.txt", _ctx(second))
        # The write is refused (not read), not a crash, and a warning is logged.
        assert "read-before-write" in caplog.text
