"""Durable record of an inbound webhook fire, written before the 202 so a crash cannot lose the delivery (senders do not
retry a 202).

The row id is the fire id plus a random suffix (two events of one trigger in one millisecond would otherwise collide).
Delivery is at-least-once and not idempotent for repeated POSTs: startup recovery re-dispatches ``pending`` rows past a
grace window.
Retention deletes only ``done`` / ``failed`` rows by ``completed_at``, never ``pending`` work by age.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, Field, PlainSerializer

from primer.model.common import Identifiable


WebhookDeliveryStatus = Literal["pending", "done", "failed"]


def _as_utc(value: datetime) -> datetime:
    """Canonical webhook timestamps as aware UTC datetimes."""
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _serialize_timestamp(
    value: datetime,
) -> str:
    """Use a fixed-width UTC spelling so JSON text order is time order."""
    value = _as_utc(value)
    return (
        f"{value.year:04d}-{value.month:02d}-{value.day:02d}T"
        f"{value.hour:02d}:{value.minute:02d}:{value.second:02d}."
        f"{value.microsecond:06d}Z"
    )


WebhookTimestamp = Annotated[
    datetime,
    AfterValidator(_as_utc),
    PlainSerializer(_serialize_timestamp, return_type=str, when_used="json"),
]


class WebhookDelivery(Identifiable):
    """Persisted record of one inbound webhook fire.

    ``id`` is endpoint-computed (``fire_id`` + a random per-request suffix)
    and never auto-generated, so the model carries no ``_id_prefix`` -
    callers always supply the id.
    """

    trigger_id: str = Field(
        ...,
        min_length=1,
        description="Trigger whose subscriptions this delivery dispatches.",
    )
    extra_context: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Snapshot of the fire_context extras the endpoint captured "
            "(webhook_body / webhook_headers / webhook_query / "
            "webhook_method), replayed verbatim on re-dispatch."
        ),
    )
    status: WebhookDeliveryStatus = Field(
        default="pending",
        description="pending -> done/failed. Recovery re-fires stale 'pending'.",
    )
    created_at: WebhookTimestamp = Field(
        ...,
        description=(
            "When the endpoint accepted the webhook (the fire instant), "
            "normalized to UTC. Naive input is interpreted as UTC."
        ),
    )
    completed_at: WebhookTimestamp | None = Field(
        default=None,
        description=(
            "When the dispatch was marked done/failed, normalized to UTC; "
            "None while pending. Naive input is interpreted as UTC."
        ),
    )
    attempts: int = Field(
        default=0,
        ge=0,
        description=(
            "Dispatch attempts STARTED for this delivery. Written by whoever "
            "starts one: the endpoint creates the row with 1 (its "
            "BackgroundTask) and startup recovery bumps it BEFORE each "
            "re-dispatch, so an attempt that crashes the process is still "
            "counted. Recovery abandons the row (marks it 'failed') once it "
            "reaches the attempt cap, which stops a poison-pill delivery from "
            "re-firing on every boot forever."
        ),
    )
    fire_id: str | None = Field(
        default=None,
        description=(
            "Correlation token of the fire this delivery dispatched. Written "
            "when the dispatch completes; None while pending."
        ),
    )
    results: list[dict[str, Any]] = Field(
        default_factory=list,
        description=(
            "Per-run outcome envelopes {artefact_id, final_text} for an "
            "interactive webhook. Empty for a fire-and-forget delivery."
        ),
    )


__all__ = ["WebhookDelivery", "WebhookDeliveryStatus", "WebhookTimestamp"]
