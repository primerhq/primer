"""Docs for the ``webhooks`` toolset: the generated REST tools for inbound
webhook delivery.

Written from the router in ``primer/api/routers/webhooks.py``: the endpoint
is mounted without the auth dependency - the capability token in the path
is the authenticator, and an optional HMAC-SHA256 signature (``X-Primer-Signature``
over the timestamp and body when ``X-Primer-Timestamp`` is present) adds
replay protection. Delivery is at-least-once: a sender retry lands a new
delivery.
"""

from __future__ import annotations

from primer.model.chat import ToolExample
from primer.toolset.tool_docs import ToolDoc, ToolErrorDoc

DOCS: dict[str, ToolDoc] = {
    "receive_webhook": ToolDoc(
        purpose=(
            "Receive an inbound webhook and dispatch the trigger's "
            "subscriptions."
        ),
        when=(
            "Use when acting as the sending system for a webhook trigger: "
            "send the raw body bytes (base64 here) with the trigger's "
            "capability token, the signature and timestamp headers when the "
            "trigger has an HMAC secret, and any query parameters to "
            "deliver with the fire context. The call answers before the "
            "subscriptions run - use ``get_webhook_delivery`` to poll the "
            "result."
        ),
        returns=(
            "{delivery_id, status}: accepted for a normal fire - poll the "
            "delivery_id for the run results; an interactive trigger "
            "answers {fire_id, results} when the fired run finishes within "
            "its wait cap, else {delivery_id, status: pending}."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no webhook trigger holds this token",
            ),
            ToolErrorDoc(
                type="forbidden",
                meaning="the webhook trigger is disabled",
            ),
            ToolErrorDoc(
                type="bad-request",
                meaning="a missing or wrong HMAC signature, an exact replay inside the window, or a body over the 1 MB cap",
            ),
            ToolErrorDoc(
                type="unavailable",
                meaning="this token's rate limit is exhausted; slow down",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while looking up the trigger; retry",
            ),
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="the REST dispatch timed out; the API is up but this call was slow; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "token": "0f3a7c2e91b4d65830f2a4c6e8b0d2f4",
                    "body": "eyJkZXBsb3ltZW50IjoiY2kifQ==",
                    "signature": "sha256=9b7d3f1a5c8e2b4d6f0a1c3e5b7d9f1a2c4e6b8d0f2a4c6e8b0d1f3a5c7e9b0d",
                    "timestamp": "1796306400",
                },
                returns=(
                    '{"delivery_id":"fire-trg-5a9e1c4d8b02-0851-a3f2c1b0",'
                    '"status":"accepted"}'
                ),
            ),
            ToolExample(
                args={"token": "1a2b3c4d5e6f708192a3b4c5d6e7f809"},
                returns=(
                    "error not-found: no webhook found for this token"
                ),
            ),
        ),
    ),
    "get_webhook_delivery": ToolDoc(
        purpose="Poll one webhook delivery for its result.",
        when=(
            "Use when you need the outcome of a webhook fire after "
            "``receive_webhook`` answered accepted, with the same capability "
            "token, to follow the fired run until its results are recorded; "
            "delivery rows are at-least-once, so a sender retry is a "
            "different delivery."
        ),
        returns=(
            "{delivery_id, status, fire_id, results}: the delivery's status "
            "(pending until the dispatch records its outcome), the fire id "
            "once fired, and the per-subscription results."
        ),
        errors=(
            ToolErrorDoc(
                type="not-found",
                meaning="no webhook trigger holds this token, or the delivery does not belong to it",
            ),
            ToolErrorDoc(
                type="unavailable",
                meaning="this token's rate limit is exhausted; slow down",
            ),
            ToolErrorDoc(
                type="backend-error",
                meaning="an internal failure while reading the delivery row; retry",
            ),
            ToolErrorDoc(
                type="route-tool-timeout",
                meaning="the REST dispatch timed out; the API is up but this call was slow; retry",
            ),
        ),
        examples=(
            ToolExample(
                args={
                    "token": "0f3a7c2e91b4d65830f2a4c6e8b0d2f4",
                    "delivery_id": "fire-trg-5a9e1c4d8b02-0851-a3f2c1b0",
                },
                returns=(
                    '{"delivery_id":"fire-trg-5a9e1c4d8b02-0851-a3f2c1b0",'
                    '"status":"completed","fire_id":"fire-trg-5a9e1c4d8b02-0851",'
                    '"results":[{"subscription_id":"sb-4e1d2c3b9a08","ok":true}]}'
                ),
            ),
            ToolExample(
                args={
                    "token": "0f3a7c2e91b4d65830f2a4c6e8b0d2f4",
                    "delivery_id": "fire-trg-5a9e1c4d8b02-0851-9f8e7d6c",
                },
                returns=(
                    "error not-found: no delivery found for this webhook"
                ),
            ),
        ),
    ),
}
