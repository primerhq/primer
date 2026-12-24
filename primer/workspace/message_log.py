"""A session's ``messages.jsonl``, parsed once per session and continued with only the appended bytes.

A file whose prefix changed (shrunk or rewritten) discards the cache, only whole lines are folded, parsing runs off the
loop, and ``verify`` mode (``PRIMER_SESSION_LOG_VERIFY_READS``) checks every cached answer against a full parse.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from primer.model.chat import Message
from primer.workspace.segments import SessionLog
from primer.workspace.session import CompactionFold, HistoryFold, LastCompaction, last_compaction_state, reconstruct_compacted_history

if TYPE_CHECKING:
    from primer.agent.context_edits import AnchoredMessage

#: How many bytes before the folded end a continued read starts at, to tell that the log still begins with what was folded.
_GUARD_BYTES = 256

Reader = Callable[[], Awaitable[bytes | None]]
Stat = Callable[[], Awaitable[tuple[int, int] | None]]


class MessageLogMismatch(AssertionError):
    """Verify mode: a cached read differs from a full parse of the same bytes."""


@dataclass(frozen=True)
class LogView:
    """What the log said when it was last read."""

    history: list[Message]
    compaction: LastCompaction
    max_seq: int
    size: int
    """The log's logical size: the bytes the single file would hold, segments counted."""
    start_offset: int = 0
    """Where in the log the folded range began (0 unless the read started at a later segment, the one that holds the newest compaction marker)."""
    anchored_history: list[AnchoredMessage] = field(default_factory=list)
    """The same history with each message's anchor in the log's anchor stream (the soft-compaction layer's view; the plain ``history`` is its projection)."""
    next_anchor: int = 0
    """The anchor stream's next number: the Message lines and replace records the log holds. A writer of a ``history_edit`` replace record (or a marker's ``kept_tail_anchors``) counts from this so the fold re-anchors what it wrote the same way."""


_verify_configured = False
_append_only_configured: bool | None = None


def set_append_only_default(on: bool | None) -> None:
    """``WorkerConfig.session_log_append_only``: write a session's log by appending new lines; ``None`` forgets."""
    global _append_only_configured
    _append_only_configured = None if on is None else bool(on)


def append_only_default() -> bool:
    """An explicit setting, else ``PRIMER_SESSION_LOG_APPEND_ONLY``, else on."""
    if _append_only_configured is not None:
        return _append_only_configured
    env = os.environ.get("PRIMER_SESSION_LOG_APPEND_ONLY", "")
    return True if env == "" else env not in ("0", "false", "False")


def apply_worker_config(config) -> None:
    """Apply a ``WorkerConfig``'s session log settings to this process (worker or API-only): the flags are
    process-wide.
    """
    from primer.workspace.segments import DEFAULT_SEGMENT_BYTES, set_segment_bytes_default

    # A value that is the default is NOT recorded as a choice: the environment (how a suite is run append-only or segmented) still decides then.
    set_verify_default(config.session_log_verify_reads)
    set_append_only_default(None if config.session_log_append_only else False)
    set_segment_bytes_default(None if config.session_log_segment_bytes == DEFAULT_SEGMENT_BYTES else config.session_log_segment_bytes)


def set_verify_default(on: bool) -> None:
    """``WorkerConfig.session_log_verify_reads``: verify every cached read of every session (the canary setting)."""
    global _verify_configured
    _verify_configured = bool(on)


def verify_default() -> bool:
    return _verify_configured or os.environ.get("PRIMER_SESSION_LOG_VERIFY_READS", "") not in ("", "0", "false", "False")


class MessageLogCache:
    def __init__(self, *, verify: bool | None = None) -> None:
        self.verify = verify_default() if verify is None else verify
        self._lock = asyncio.Lock()
        self._reset()
        self.reads = 0          # reads of the file (counters for the perf tests)
        self.parsed_bytes = 0   # bytes handed to a parser

    def _reset(self) -> None:
        self._raw = b""
        self._consumed = 0
        self._start = 0                       # the logical offset of self._raw[0] (segmented reads start at the newest marker's segment)
        self._total: int | None = None        # the logical size when the log was last folded to its end
        self._stat: tuple[int, int] | None = None
        self._history = HistoryFold()
        self._compaction = CompactionFold()

    def invalidate(self) -> None:
        self._reset()

    async def view(self, read: Reader, stat: Stat | None = None) -> LogView:
        async with self._lock:
            return await self._view(read, stat)

    async def view_log(self, log: SessionLog) -> LogView:
        """The segmented log's view, continued with only the new bytes.

        A cold read starts at the segment with the newest compaction marker; a later one re-reads a guard window to
        check that what was folded is unchanged, else discards the cache.
        """
        async with self._lock:
            segments = await log.segments()
            total = sum(s.size for s in segments)
            # An unchanged log is answered from the fold whether or not reads are verified (verify checks what a real read folded, as `_view` does).
            if self._total == total and self._consumed == len(self._raw):
                return self._snapshot()
            self.reads += 1
            guard = self._raw[-_GUARD_BYTES:] if self._consumed else b""
            at = self._start + self._consumed - len(guard)
            tail = await log.read_from(at, segments=segments) if self._consumed and total >= self._start + self._consumed else None
            if tail is not None and tail[: len(guard)] == guard:
                raw = self._raw[: self._consumed] + tail[len(guard):]
            else:
                self._reset()
                self._start, raw = await log.since_last_marker(segments=segments)
            view = await asyncio.to_thread(self._advance, raw, None)
            if raw.endswith(b"\n") or not raw:
                self._total = total
            if self.verify:
                await asyncio.to_thread(self._check, raw if self._start == 0 else await log.read_all(), view)
            return view

    async def _view(self, read: Reader, stat: Stat | None) -> LogView:
        current = await stat() if stat is not None else None
        if current is not None and current == self._stat and self._consumed == len(self._raw):
            return self._snapshot()
        self.reads += 1
        raw = await read() or b""
        view = await asyncio.to_thread(self._advance, raw, current)
        if self.verify:
            await asyncio.to_thread(self._check, raw, view)
        return view

    def _advance(self, raw: bytes, stat: tuple[int, int] | None) -> LogView:
        if not raw.endswith(b"\n") and raw:
            # A partial last line: answer for the whole text without keeping any of it (the line may still be growing).
            return self._full(raw)
        if not raw.startswith(self._raw[: self._consumed]) or len(raw) < self._consumed:
            self._reset()
        tail = raw[self._consumed:]
        if tail:
            lines = tail.decode("utf-8").splitlines()
            self.parsed_bytes += len(tail)
            self._history.feed(lines)
            self._compaction.feed(lines)
            self._raw, self._consumed = raw, len(raw)
        self._stat = stat
        return self._snapshot()

    def _snapshot(self) -> LogView:
        return LogView(
            history=self._history.messages(), compaction=self._compaction.state(), max_seq=self._compaction.max_seq,
            size=self._start + self._consumed, start_offset=self._start,
            anchored_history=self._history.messages_anchored(), next_anchor=self._history.next_anchor,
        )

    @staticmethod
    def _full(raw: bytes) -> LogView:
        lines = raw.decode("utf-8").splitlines()
        history, compaction = HistoryFold(), CompactionFold()
        history.feed(lines)
        compaction.feed(lines)
        return LogView(
            history=history.messages(), compaction=compaction.state(), max_seq=compaction.max_seq, size=len(raw),
            anchored_history=history.messages_anchored(), next_anchor=history.next_anchor,
        )

    def _check(self, raw: bytes, view: LogView) -> None:
        lines = raw.decode("utf-8").splitlines()
        want = reconstruct_compacted_history(lines)
        if [m.model_dump(mode="json") for m in view.history] != [m.model_dump(mode="json") for m in want]:
            raise MessageLogMismatch("the cached history differs from a full parse of messages.jsonl")
        if view.compaction != last_compaction_state(lines):
            raise MessageLogMismatch("the cached compaction state differs from a full parse of messages.jsonl")
        full = self._full(raw)
        if view.max_seq != full.max_seq:
            raise MessageLogMismatch("the cached highest event-log seq differs from a full parse of messages.jsonl")


__all__ = ["LogView", "MessageLogCache", "MessageLogMismatch", "append_only_default", "apply_worker_config", "set_append_only_default", "set_verify_default", "verify_default"]
