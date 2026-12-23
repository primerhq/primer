"""An in-memory ring buffer of recent log records for diagnostics.

The self-repair tools read the process's own recent logs from here instead
of a file. The buffer is a ``logging.Handler`` installed on the root logger
by ``primer.common.log.configure_logging``: every record the process logs
is appended to a bounded deque, so the memory stays capped at ``maxlen``
records no matter how long the process runs. Stored messages and exception
texts are redacted with the span redaction's ``redact_text`` and capped at
:data:`MAX_CHARS` characters, so one huge record cannot blow the buffer's
memory (review focus 1).
"""

from __future__ import annotations

import contextlib
import logging
import threading
import traceback
from collections import deque
from collections.abc import Iterator
from contextvars import ContextVar
from datetime import datetime
from typing import Any

from primer.observability.span_redaction import redact_text

# A single stored message or exception text never exceeds this.
MAX_CHARS = 8192

DEFAULT_RECORDS = 5000

# The session whose turn is running now (None outside a turn). The turn
# runners set it via ``current_session``; ``SessionIdFilter`` stamps it onto
# records that carry no session of their own, so the buffer's session_id
# filter finds a session's records even when the call site did not pass
# ``extra={"session_id": ...}``.
current_session_id: ContextVar[str | None] = ContextVar("current_session_id", default=None)

_buffer: "LogBuffer | None" = None


@contextlib.contextmanager
def current_session(session_id: str) -> Iterator[None]:
    """The context of a session turn; records logged inside it carry its id."""
    token = current_session_id.set(session_id)
    try:
        yield
    finally:
        current_session_id.reset(token)


class SessionIdFilter(logging.Filter):
    """Stamp ``record.session_id`` from ``current_session_id`` when the record has none."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "session_id", None) and (
            session_id := current_session_id.get()
        ) is not None:
            record.session_id = session_id
        return True


class LogBuffer(logging.Handler):
    """A ring buffer over a locked ``deque(maxlen=n)`` of stored records.

    Every stored record is a dict with ``timestamp`` (epoch seconds),
    ``level`` (the level name), ``logger`` (the logger name), ``message``
    (redacted and capped), ``session_id`` and ``trace_id`` (the correlation
    attributes already on the record, or ``None``), and ``exception``
    (redacted and capped, only when the record carried an exception).
    """

    def __init__(self, maxlen: int = DEFAULT_RECORDS) -> None:
        super().__init__()
        self._records: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            stored: dict[str, Any] = {
                "timestamp": record.created,
                "level": record.levelname,
                "logger": record.name,
                "message": redact_text(record.getMessage())[:MAX_CHARS],
                "session_id": getattr(record, "session_id", None),
                "trace_id": getattr(record, "otelTraceID", None),
            }
            if record.exc_info and record.exc_info[0] is not None:  # (None, None, None): exc_info=True outside an except
                stored["exception"] = redact_text(
                    "".join(traceback.format_exception(*record.exc_info))
                )[:MAX_CHARS]
            with self._lock:
                self._records.append(stored)
        except Exception:
            self.handleError(record)

    def records(
        self,
        *,
        min_level: str | None = None,
        logger_prefix: str | None = None,
        contains: str | None = None,
        session_id: str | None = None,
        trace_id: str | None = None,
        since: datetime | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """The buffered records, oldest first.

        Every filter is optional and ANDed; ``limit`` keeps the newest
        ``n`` of the filtered result.
        """
        min_number = logging.getLevelName(min_level) if min_level else 0
        if not isinstance(min_number, int):
            raise ValueError(f"unknown log level: {min_level!r}")
        since_timestamp = since.timestamp() if since is not None else None
        with self._lock:
            snapshot = list(self._records)
        kept = [
            stored
            for stored in snapshot
            if logging.getLevelName(stored["level"]) >= min_number
            and (logger_prefix is None or stored["logger"].startswith(logger_prefix))
            and (contains is None or contains in stored["message"])
            and (session_id is None or stored["session_id"] == session_id)
            and (trace_id is None or stored["trace_id"] == trace_id)
            and (since_timestamp is None or stored["timestamp"] >= since_timestamp)
        ]
        if limit is not None:
            kept = kept[-limit:]
        return kept


def get_log_buffer(maxlen: int | None = None) -> LogBuffer:
    """The process-wide buffer, created on first call (default size).

    A ``maxlen`` given while a buffer already exists is ignored, so
    reconfiguring the logging never drops the buffered records.
    """
    global _buffer
    if _buffer is None:
        _buffer = LogBuffer(maxlen=maxlen if maxlen is not None else DEFAULT_RECORDS)
    return _buffer


__all__ = ["LogBuffer", "SessionIdFilter", "current_session", "current_session_id", "get_log_buffer", "DEFAULT_RECORDS", "MAX_CHARS"]
