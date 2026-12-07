"""Unit tests for primer.observability.span_buffer (self-repair Task 1)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.trace import Status, StatusCode

from primer.observability.span_buffer import SpanBuffer, get_span_buffer
from primer.observability.span_redaction import RedactingSpanExporter


def _buffered_tracer(maxlen: int) -> tuple[SpanBuffer, object]:
    """A tracer whose finished spans land in a fresh buffer of ``maxlen``."""
    buffer = SpanBuffer(maxlen=maxlen)
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(RedactingSpanExporter(buffer)))
    return buffer, provider.get_tracer("test")


def test_span_buffer_bounds_and_error_filter() -> None:
    buffer, tracer = _buffered_tracer(2)
    first = tracer.start_span("first")
    first.end()
    second = tracer.start_span("second")
    second.set_status(Status(status_code=StatusCode.ERROR))
    second.end()
    third = tracer.start_span("third")
    third.end()

    spans = buffer.spans()
    assert [s["name"] for s in spans] == ["second", "third"]
    assert [s["name"] for s in buffer.spans(errors_only=True)] == ["second"]
    for span in spans:
        assert set(span) >= {
            "trace_id", "span_id", "parent_id", "name", "status",
            "start", "end", "attributes",
        }


def test_filters_narrow_the_result() -> None:
    buffer, tracer = _buffered_tracer(10)
    with tracer.start_as_current_span("alpha.step"):
        with tracer.start_as_current_span("beta.step") as beta:
            beta.set_status(Status(status_code=StatusCode.ERROR))

    spans = buffer.spans()
    # The child ends before the parent, so completion order.
    assert [s["name"] for s in spans] == ["beta.step", "alpha.step"]
    assert spans[0]["parent_id"] == spans[1]["span_id"]
    assert [
        s["name"] for s in buffer.spans(trace_id=spans[1]["trace_id"])
    ] == ["beta.step", "alpha.step"]
    assert [s["name"] for s in buffer.spans(name_prefix="beta")] == ["beta.step"]
    # limit keeps the last (most recently ended) of the filtered result.
    assert [s["name"] for s in buffer.spans(limit=1)] == ["alpha.step"]
    # since: both spans started within the last second.
    since = datetime.now(timezone.utc) - timedelta(seconds=1)
    assert [s["name"] for s in buffer.spans(since=since)] == ["beta.step", "alpha.step"]


def test_the_configured_span_buffer_size_reaches_the_buffer() -> None:
    # The lifespan sizes the process-wide buffer from
    # config.self_repair.span_buffer_spans before tracing.setup wires its
    # processor (setup reuses the existing singleton). The keep-bound is
    # proven with a provider this test builds itself: the global tracer
    # provider is set once per process, so an earlier test's setup would
    # pin it to its own buffer, not the one created here.
    import primer.observability.span_buffer as span_buffer_module

    from primer.api import _app_lifespan
    from primer.api.config import AppConfig, SelfRepairConfig

    previous = span_buffer_module._buffer
    span_buffer_module._buffer = None
    try:
        _app_lifespan._size_span_buffer(
            AppConfig(self_repair=SelfRepairConfig(span_buffer_spans=3))
        )
        buffer = get_span_buffer()
        assert buffer._spans.maxlen == 3
        provider = TracerProvider()
        provider.add_span_processor(
            SimpleSpanProcessor(RedactingSpanExporter(buffer))
        )
        tracer = provider.get_tracer("test")
        for number in range(5):
            span = tracer.start_span(f"span-{number}")
            span.end()
        assert [s["name"] for s in buffer.spans()] == ["span-2", "span-3", "span-4"]
    finally:
        span_buffer_module._buffer = previous


def test_get_span_buffer_returns_a_singleton() -> None:
    assert get_span_buffer() is get_span_buffer()
