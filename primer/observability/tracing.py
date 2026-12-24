"""OTEL tracing setup: call :func:`setup` once at startup, then :func:`get_tracer` for custom spans."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
from opentelemetry.trace import Status, StatusCode

from primer.common.log import redact_credentials

if TYPE_CHECKING:
    from primer.api.config import ObservabilityConfig

logger = logging.getLogger(__name__)

# Module-level provider reference so get_tracer() always routes to the
# same provider regardless of whether setup() has been called.
_provider: TracerProvider | None = None


def setup(config: "ObservabilityConfig") -> None:
    """Wire the TracerProvider and auto-instrumentors; a no-op when tracing is disabled. Safe to call again.

    Without ``otlp_endpoint`` spans are recorded in-process and not exported.
    """
    global _provider  # noqa: PLW0603

    if not config.enabled or not config.traces_enabled:
        logger.debug("tracing disabled via config; skipping setup")
        return

    resource = Resource.create({
        "service.name": config.service_name,
        "service.namespace": config.service_namespace,
    })

    provider = TracerProvider(resource=resource)

    if config.otlp_endpoint:
        try:
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
                OTLPSpanExporter,
            )
            from primer.observability.span_redaction import RedactingSpanExporter

            # Every finished span crosses the wrapper once: the auto-instrumentors' spans carry credentials that ``span`` never sees.
            exporter = RedactingSpanExporter(OTLPSpanExporter(
                endpoint=config.otlp_endpoint,
                headers=config.otlp_headers or {},
            ))
            provider.add_span_processor(BatchSpanProcessor(exporter))
            logger.info(
                "tracing: OTLP exporter wired to %s", config.otlp_endpoint
            )
        except Exception:
            logger.exception(
                "tracing: failed to wire OTLP exporter; traces will not be exported"
            )

    # The span buffer runs with or without OTLP (the self-repair tools read it), behind the redacting wrapper.
    from primer.observability.span_buffer import get_span_buffer
    from primer.observability.span_redaction import RedactingSpanExporter

    provider.add_span_processor(
        SimpleSpanProcessor(RedactingSpanExporter(get_span_buffer()))
    )

    trace.set_tracer_provider(provider)
    _provider = provider

    # Each instrumentor is guarded, so one failing library does not stop the others.
    _install_auto_instrumentors()


def _install_auto_instrumentors() -> None:
    """Install FastAPI, asyncpg, and httpx auto-instrumentors."""
    try:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        FastAPIInstrumentor().instrument()
        logger.debug("tracing: FastAPIInstrumentor installed")
    except Exception:
        logger.exception("tracing: FastAPIInstrumentor install failed")

    try:
        from opentelemetry.instrumentation.asyncpg import AsyncPGInstrumentor
        AsyncPGInstrumentor().instrument()
        logger.debug("tracing: AsyncPGInstrumentor installed")
    except Exception:
        logger.exception("tracing: AsyncPGInstrumentor install failed")

    try:
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
        HTTPXClientInstrumentor().instrument()
        logger.debug("tracing: HTTPXClientInstrumentor installed")
    except Exception:
        logger.exception("tracing: HTTPXClientInstrumentor install failed")


def get_tracer(name: str) -> trace.Tracer:
    """A tracer from the :func:`setup` provider, else from the OTEL global (possibly a no-op)."""
    if _provider is not None:
        return _provider.get_tracer(name)
    # Fall back to the OTEL global — this is the ProxyTracerProvider or the
    # SDK no-op provider; it always supports get_tracer().
    return trace.get_tracer(name)


def record_failure(span: trace.Span, exc: BaseException) -> None:
    """Record ``exc`` on ``span`` as its type and a credential-masked message, with no stacktrace.

    The SDK's ``record_exception`` exports the raw message and a stacktrace that ends in it. Nothing is rendered when the span is
    not recording.
    """
    if not span.is_recording():
        return
    try:
        message = redact_credentials(str(exc))
    except Exception:  # noqa: BLE001 - a raising __str__ must not turn a span record into a second failure
        message = ""
    cls = type(exc)
    type_name = cls.__qualname__ if cls.__module__ in ("builtins", None) else f"{cls.__module__}.{cls.__qualname__}"
    span.add_event("exception", {"exception.type": type_name, "exception.message": message})
    span.set_status(Status(StatusCode.ERROR, f"{cls.__name__}: {message}" if message else cls.__name__))


@contextmanager
def span(tracer: trace.Tracer, name: str) -> Iterator[trace.Span]:
    """``start_as_current_span`` that records a failure with :func:`record_failure`, for blocks whose errors carry outside text.

    A ``BaseException`` (cancel) is not recorded. Use it in a ``with`` statement only: as a decorator on an ``async def`` it would
    cover creating the coroutine, not running it.
    """
    with tracer.start_as_current_span(name, record_exception=False, set_status_on_exception=False) as current:
        try:
            yield current
        except Exception as exc:
            record_failure(current, exc)
            raise


__all__ = ["setup", "get_tracer", "span", "record_failure"]
