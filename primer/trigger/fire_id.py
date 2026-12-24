"""Deterministic fire ids."""

from __future__ import annotations
from datetime import datetime


def make_fire_id(trigger_id: str, instant: datetime) -> str:
    """``fire-<trigger_id>-<ms>`` of the logical instant: a scheduled trigger passes its tick so a redelivery dedups.

    Callers without one (one-off and event fires) pass ``fired_at``.
    """
    ms = int(instant.timestamp() * 1000)
    return f"fire-{trigger_id}-{ms}"


__all__ = ["make_fire_id"]
