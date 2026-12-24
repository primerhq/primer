"""OTEL log correlation: put ``otelTraceID`` and ``otelSpanID`` on every record made inside a span.

Call :func:`install_log_correlation` after the TracerProvider is configured. Records outside a span get nothing.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from opentelemetry.trace import Span

logger = logging.getLogger(__name__)


def _log_hook(span: "Span", record: logging.LogRecord) -> None:  # noqa: ARG001
    """Put the span's ids on the record, as hex strings."""
    ctx = span.get_span_context()
    record.otelTraceID = format(ctx.trace_id, "032x")
    record.otelSpanID = format(ctx.span_id, "016x")


def install_log_correlation() -> None:
    """Install the OTEL log hook without touching the log format. Safe to call again."""
    try:
        from opentelemetry.instrumentation.logging import LoggingInstrumentor

        # enable_log_auto_instrumentation=False: else the instrumentor adds an OTel LoggingHandler to the root logger that ships raw
        # ``exc_info`` past Primer's credential filter. Correlation needs only the hook.
        LoggingInstrumentor().instrument(
            set_logging_format=False,
            log_hook=_log_hook,
            enable_log_auto_instrumentation=False,
        )
        logger.debug("logging_integration: log-correlation hook installed")
    except Exception:
        logger.exception(
            "logging_integration: failed to install log-correlation hook; "
            "trace_id will not appear in logs"
        )


__all__ = ["install_log_correlation"]
