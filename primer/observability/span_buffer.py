"""An in-memory ring buffer of finished spans for diagnostics.

The self-repair tools read recent spans from here. ``SpanBuffer`` is an
OTel ``SpanExporter`` kept behind a ``SimpleSpanProcessor`` and wrapped in
the existing ``RedactingSpanExporter`` (wired by ``primer.observability.
tracing.setup`` whether or not OTLP is configured), so every finished span
crosses the redaction once and is then appended to a bounded deque, keeping
the memory capped at ``maxlen`` spans.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import StatusCode

DEFAULT_SPANS = 2000

_buffer: "SpanBuffer | None" = None


class SpanBuffer(SpanExporter):
    """A ring buffer over a locked ``deque(maxlen=n)`` of stored spans.

    Every stored span is a dict with ``trace_id`` and ``span_id`` (hex,
    as in the log correlation attributes), ``parent_id`` (hex or
    ``None``), ``name``, ``status`` (the status code name, or ``None``),
    ``start`` and ``end`` (epoch microseconds) and ``attributes``.
    """

    def __init__(self, maxlen: int = DEFAULT_SPANS) -> None:
        self._spans: deque[dict[str, Any]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        with self._lock:
            for span in spans:
                self._spans.append(_span_dict(span))
        return SpanExportResult.SUCCESS

    def spans(
        self,
        *,
        trace_id: str | None = None,
        name_prefix: str | None = None,
        errors_only: bool = False,
        since: datetime | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """The buffered spans, in the order they ended.

        A child span ends before its parent, so the order is completion
        order, not start order. Every filter is optional and ANDed;
        ``since`` compares the span's start; ``limit`` keeps the last
        ``n`` of the filtered result (the most recently ended).
        """
        since_micros = int(since.timestamp() * 1_000_000) if since is not None else None
        with self._lock:
            snapshot = list(self._spans)
        kept = [
            stored
            for stored in snapshot
            if (trace_id is None or stored["trace_id"] == trace_id)
            and (name_prefix is None or stored["name"].startswith(name_prefix))
            and (not errors_only or stored["status"] == StatusCode.ERROR.name)
            and (since_micros is None or stored["start"] >= since_micros)
        ]
        if limit is not None:
            kept = kept[-limit:]
        return kept

    def shutdown(self) -> None:
        # Nothing to flush: the buffer is the destination.
        pass

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return True


def _span_dict(span: ReadableSpan) -> dict[str, Any]:
    status = span.status
    return {
        "trace_id": format(span.context.trace_id, "032x"),
        "span_id": format(span.context.span_id, "016x"),
        "parent_id": format(span.parent.span_id, "016x") if span.parent is not None else None,
        "name": span.name,
        "status": status.status_code.name if status is not None else None,
        "start": span.start_time,
        "end": span.end_time,
        "attributes": dict(span.attributes or {}),
    }


def get_span_buffer(maxlen: int | None = None) -> SpanBuffer:
    """The process-wide buffer, created on first call (default size).

    A ``maxlen`` given while a buffer already exists is ignored, so
    reconfiguring the tracing never drops the buffered spans.
    """
    global _buffer
    if _buffer is None:
        _buffer = SpanBuffer(maxlen=maxlen if maxlen is not None else DEFAULT_SPANS)
    return _buffer


__all__ = ["SpanBuffer", "get_span_buffer", "DEFAULT_SPANS"]
