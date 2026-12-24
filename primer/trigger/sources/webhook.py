"""Webhook trigger source: fires on a POST to ``/v1/webhooks/{token}``, not claim-driven.

The fire_context carries the webhook payload fields for dispatchers and templates.
"""

from __future__ import annotations

from datetime import datetime

from primer.model.trigger import Trigger


class WebhookSource:
    """Source for kind='webhook' triggers: no claim machine, dispatched on arrival."""

    kind = "webhook"
    eligible_for_claim = False

    def compute_next_fire_at(
        self,
        trigger: Trigger,
        *,
        now: datetime,
    ) -> datetime | None:
        # Webhook triggers never have a scheduled next_fire_at.
        return None

    def build_fire_context(
        self,
        trigger: Trigger,
        *,
        fired_at: datetime,
        scheduled_for: datetime | None = None,
        # Webhook-specific extras injected by the inbound endpoint.
        webhook_body: str | None = None,
        webhook_headers: dict | None = None,
        webhook_query: dict | None = None,
        webhook_method: str = "POST",
    ) -> dict:
        ctx: dict = {
            "trigger_id": trigger.id,
            "trigger_slug": trigger.slug,
            "kind": "webhook",
            "fired_at": fired_at.isoformat(),
            "scheduled_for": None,
        }
        if webhook_body is not None:
            ctx["webhook_body"] = webhook_body
        if webhook_headers is not None:
            ctx["webhook_headers"] = webhook_headers
        if webhook_query is not None:
            ctx["webhook_query"] = webhook_query
        ctx["webhook_method"] = webhook_method
        return ctx


__all__ = ["WebhookSource"]
