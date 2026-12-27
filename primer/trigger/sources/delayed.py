"""Delayed (one-off) trigger source."""

from __future__ import annotations

from datetime import datetime

from primer.model.trigger import Trigger
from primer.trigger.cron import CLOCK_SKEW


class DelayedSource:
    """Source for kind='delayed' triggers: fires once at ``config.fire_at``, then the caller disables it."""

    kind = "delayed"
    eligible_for_claim = True

    def compute_next_fire_at(
        self,
        trigger: Trigger,
        *,
        now: datetime,
    ) -> datetime | None:
        # A test fire before the time also sets last_fired_at and does not spend it. The real one may be CLOCK_SKEW early.
        fire_at = trigger.config.fire_at
        if trigger.last_fired_at is not None and trigger.last_fired_at >= fire_at - CLOCK_SKEW:
            return None
        return fire_at

    def build_fire_context(
        self,
        trigger: Trigger,
        *,
        fired_at: datetime,
        scheduled_for: datetime | None = None,
    ) -> dict:
        return {
            "trigger_id": trigger.id,
            "trigger_slug": trigger.slug,
            "kind": "delayed",
            "fired_at": fired_at.isoformat(),
            "scheduled_for": scheduled_for.isoformat() if scheduled_for else None,
        }


__all__ = ["DelayedSource"]
