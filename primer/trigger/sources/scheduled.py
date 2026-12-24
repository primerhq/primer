"""Scheduled (cron) trigger source."""

from __future__ import annotations

from datetime import datetime

from primer.model.trigger import Trigger
from primer.trigger.cron import next_fire_at


class ScheduledSource:
    """Source for kind='scheduled' triggers: recurring cron fires; ``catchup`` (one, all, none) handles missed ticks."""

    kind = "scheduled"
    eligible_for_claim = True

    def compute_next_fire_at(
        self,
        trigger: Trigger,
        *,
        now: datetime,
    ) -> datetime | None:
        cfg = trigger.config
        return next_fire_at(cfg.cron, cfg.timezone, after=now)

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
            "kind": "scheduled",
            "fired_at": fired_at.isoformat(),
            "scheduled_for": scheduled_for.isoformat() if scheduled_for else None,
        }


__all__ = ["ScheduledSource"]
