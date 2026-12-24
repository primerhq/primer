"""Old names for :mod:`primer.events.registry`, re-exported for existing call sites."""

from __future__ import annotations

from primer.events.registry import (
    _reset_for_test,
    known_event_kinds as known_cdc_kinds,
    register_event_kind as register_cdc_kind,
)

__all__ = [
    "register_cdc_kind",
    "known_cdc_kinds",
    "_reset_for_test",
]
