"""Reading metrics and spans in a test."""

from __future__ import annotations

from unittest.mock import patch

import primer.observability.metrics as metrics


def patch_tracer(provider):
    return patch(
        "primer.observability.tracing.get_tracer",
        side_effect=lambda name: provider.get_tracer(name),
    )


def stale_refused_wakes() -> float:
    return metrics.session_wake_stale_refused_total._value.get()
