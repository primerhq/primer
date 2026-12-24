"""Channel trigger source: fires on an inbound ``ChannelEvent``, not claim-driven.

``fire_context["event"]`` carries the event for matchers and payload templates.
"""

from __future__ import annotations

from datetime import datetime

from primer.model.trigger import Trigger


class ChannelSource:
    """Source for kind='channel' triggers: no claim machine, dispatched on arrival."""

    kind = "channel"
    eligible_for_claim = False

    def compute_next_fire_at(
        self,
        trigger: Trigger,
        *,
        now: datetime,
    ) -> datetime | None:
        # Channel triggers never have a scheduled next_fire_at.
        return None

    def build_fire_context(
        self,
        trigger: Trigger,
        *,
        fired_at: datetime,
        scheduled_for: datetime | None = None,
        # The firing ChannelEvent injected by the inbound router.
        event=None,
    ) -> dict:
        ctx: dict = {
            "trigger_id": trigger.id,
            "trigger_slug": trigger.slug,
            "kind": "channel",
            "fired_at": fired_at.isoformat(),
            "scheduled_for": None,
        }
        if event is not None:
            ctx["event"] = (
                event.model_dump(mode="json")
                if hasattr(event, "model_dump")
                else event
            )
        return ctx


__all__ = ["ChannelSource"]
