"""Public webhook inbound endpoint, ``POST /v1/webhooks/{token}`` (no auth dependency).

The server-minted token in the path is the credential (never logged whole, never returned after creation);
``hmac_secret`` adds a signature, replay-protected only in its timestamped form. Internal errors are never shown to the
caller. A durable ``WebhookDelivery`` row is written before the 202, so delivery is at-least-once, NOT idempotent: see
``docs/dev/subsystems/triggers.md``.
Payload templates see ``webhook_body``, ``webhook_headers``, ``webhook_query`` and ``webhook_method``.
"""

from __future__ import annotations

from primer.api.route_tools import route_tool

import hashlib
import hmac
import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import JSONResponse

from primer.api.deps import (
    get_claim_engine,
    get_event_bus,
    get_storage_provider,
)
from primer.model.except_ import ConflictError
from primer.secret.placeholders import resolve_row
from primer.secret.references import referrer_identity
from primer.trigger.dispatch import fire_trigger
from primer.trigger.fire_id import make_fire_id
from primer.trigger.hold import HOLD_MAX_SECONDS, HeldFire, fire_and_hold
from primer.trigger.service import (
    ServiceDeps,
    WebhookTokenNotFound,
    get_trigger_by_webhook_token,
)
from primer.trigger.subscribers import DispatchDeps

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_BODY_LIMIT_BYTES = 1 * 1024 * 1024  # 1 MB

_RATE_LIMIT_MAX = 60
_RATE_LIMIT_WINDOW_SECS = 60

#: The ``X-Primer-Timestamp`` window; older requests are ``timestamp_stale``, so the replay cache needs no longer.
_SIGNATURE_WINDOW_SECONDS = 300

#: Accepted timestamped signatures, ``<trigger_id>:<canonical hex>`` to the wall-clock end of the signature's own
#: timestamp. A refusal never removes
#: an unexpired entry (every second replay would pass). Body-only signatures are not cached: a resend must work. First
#: level only:
#: :func:`_claim_signature` covers other replicas. A dropped entry can only let an old replay through, never refuse a
#: fresh request.
_replayed_signatures: dict[str, float] = {}
_REPLAY_CACHE_MAX_KEYS = 10_000
#: Expired shared-store rows one accepted webhook may prune; the rest wait, so no request is slowed without bound.
_PRUNE_MAX_PER_REQUEST = 100


def _evict_replayed(now: float) -> None:
    """Expired entries go first, then the oldest of the trigger holding the most, so one user cannot push another
    trigger's valid entries out.
    """
    for key in [k for k, expiry in _replayed_signatures.items() if expiry <= now]:
        del _replayed_signatures[key]
    if len(_replayed_signatures) <= _REPLAY_CACHE_MAX_KEYS:
        return
    per_trigger: dict[str, list[str]] = {}
    for key in _replayed_signatures:
        per_trigger.setdefault(key.split(":", 1)[0], []).append(key)
    while len(_replayed_signatures) > _REPLAY_CACHE_MAX_KEYS:
        keys = per_trigger[max(per_trigger, key=lambda t: len(per_trigger[t]))]
        del _replayed_signatures[keys.pop(0)]  # that trigger's oldest entry


async def _claim_signature(
    storage_provider: Any,
    trigger_id: str,
    secret: str,
    body: bytes,
    ts_header: str,
) -> bool:
    """Record an accepted signature in the shared store; ``False`` (another replica accepted it) means ``replayed``.

    The row id derives from the key pair, so two replicas conflict on the primary key; only this insert is
    authoritative. A conflict is always live: the timestamp was just checked.
    """
    from primer.model.storage import Op
    from primer.model.webhook_signature import WebhookSignature
    from primer.storage.q import Q

    expected = hmac.new(
        secret.encode(), f"{ts_header}\n".encode() + body, hashlib.sha256,
    ).hexdigest()
    storage = storage_provider.get_storage(WebhookSignature)
    now_dt = datetime.now(timezone.utc)
    # Stored datetimes are ISO text (UTC as ``...Z``) compared lexicographically, so the bound is whole-second ISO text.
    bound = now_dt.astimezone(timezone.utc).replace(microsecond=0)
    bound = bound.isoformat().replace("+00:00", "Z")
    # Bounded per request; rows past the bound are harmless and go on a later accept.
    try:
        stale_ids = [
            row_id for row_id, _ in await storage.find_ids(
                Q(WebhookSignature).where_op("expires_at", Op.LE, bound).build(),
            )
        ][: _PRUNE_MAX_PER_REQUEST]
        for row_id in stale_ids:
            await storage.delete(row_id)
    except Exception:  # noqa: BLE001 - pruning is best effort; the insert is the arbiter
        logger.debug("webhook replay cache prune failed", exc_info=True)
    digest = hashlib.sha256(
        f"{trigger_id}\0{expected}".encode(),
    ).hexdigest()[:32]
    try:
        await storage.create(WebhookSignature(
            id=f"webhook-signature-{digest}",
            trigger_id=trigger_id,
            signature=expected,
            expires_at=datetime.fromtimestamp(
                int(ts_header) + _SIGNATURE_WINDOW_SECONDS, tz=timezone.utc,
            ),
        ))
    except ConflictError:
        return False
    return True


#: The 401 message per refusal code (the code is the contract; the message
#: is for the sender reading a 401 by hand).
_SIGNATURE_REFUSAL_MESSAGES = {
    "hmac_mismatch": "HMAC signature verification failed",
    "timestamp_invalid": "X-Primer-Timestamp must be unix seconds",
    "timestamp_stale": "X-Primer-Timestamp is outside the 5 minute window",
    "timestamp_required": "X-Primer-Timestamp is required for this trigger",
    "replayed": "This signed request was already accepted",
}

_HEADER_BLOCKLIST = frozenset({
    "authorization",
    "cookie",
    "set-cookie",
    "x-primer-signature",
    "x-primer-timestamp",
    "proxy-authorization",
    "x-forwarded-for",
    "x-real-ip",
    "transfer-encoding",
    "connection",
})

# ---------------------------------------------------------------------------
# In-process per-token rate limiter (sliding window)
# ---------------------------------------------------------------------------

#: Least recently used first. The key is the caller's path token, checked before lookup, so the map is capped.
_rate_windows: dict[str, list[float]] = {}
_RATE_LIMIT_MAX_KEYS = 10_000


def _check_rate_limit(token: str) -> bool:
    """Return True if the request is within the rate limit, False if exceeded."""
    now = time.monotonic()
    cutoff = now - _RATE_LIMIT_WINDOW_SECS
    window = [t for t in _rate_windows.pop(token, ()) if t > cutoff]
    allowed = len(window) < _RATE_LIMIT_MAX
    if allowed:
        window.append(now)
    _rate_windows[token] = window  # re-inserted: now the most recently used
    while len(_rate_windows) > _RATE_LIMIT_MAX_KEYS:
        del _rate_windows[next(iter(_rate_windows))]
    return allowed


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _filter_headers(headers: dict) -> dict:
    return {k: v for k, v in headers.items() if k.lower() not in _HEADER_BLOCKLIST}


def _verify_webhook_signature(
    secret: str,
    body: bytes,
    sig_header: str | None,
    ts_header: str | None,
    *,
    trigger_id: str,
    legacy_body_only: bool,
) -> tuple[bool, str | None]:
    """``(ok, code)`` for the signature, refusing replays.

    With ``ts_header`` it covers ``"<ts>\\n<body>"`` and the timestamp is checked first; without, the body only, while
    ``legacy_body_only`` allows it. An accepted timestamped signature is ``replayed`` until its timestamp expires.
    """
    if ts_header is not None:
        # Strict: ``isdigit()`` alone lets ``²`` through and huge digit strings overflow, both a 500. 12 digits leaves
        # headroom over unix seconds.
        if not (ts_header.isascii() and ts_header.isdigit() and len(ts_header) <= 12):
            return False, "timestamp_invalid"
        ts_value = int(ts_header)
        if abs(time.time() - ts_value) > _SIGNATURE_WINDOW_SECONDS:
            return False, "timestamp_stale"
        expected = hmac.new(
            secret.encode(), f"{ts_header}\n".encode() + body, hashlib.sha256,
        ).hexdigest()
    else:
        if not legacy_body_only:
            return False, "timestamp_required"
        expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    if not sig_header:
        return False, "hmac_mismatch"
    candidate = sig_header.removeprefix("sha256=")
    # Bytes: ``compare_digest`` raises on a non-ASCII str (a 500). ``replace`` turns unencodables into ``?``, never hex,
    # so they only mismatch.
    if not hmac.compare_digest(candidate.encode("utf-8", "replace"), expected.encode()):
        return False, "hmac_mismatch"

    if ts_header is not None:
        # Record the canonical hex, per trigger. The entry lives until the timestamp expires and a refusal never
        # consumes it.
        key = f"{trigger_id}:{expected}"
        now = time.time()
        if _replayed_signatures.get(key, 0.0) > now:
            return False, "replayed"
        _replayed_signatures[key] = ts_value + _SIGNATURE_WINDOW_SECONDS
        _evict_replayed(now)
    return True, None


def _payload_too_large() -> HTTPException:
    return HTTPException(
        status_code=413,
        detail={"code": "payload_too_large", "message": "Request body exceeds 1 MB limit"},
    )


async def _read_body_capped(request: Request, limit: int) -> bytes:
    """The body, refused at ``limit`` by its declared ``Content-Length``, else while streaming, so an over-limit body is
    never held.
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > limit:
                raise _payload_too_large()
        except ValueError:
            # A non-numeric declared length: fall through and count the bytes.
            pass
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            raise _payload_too_large()
    return bytes(body)


async def _finalize_delivery(
    storage_provider: Any,
    delivery_id: str,
    *,
    ok: bool,
    fire_id: str | None = None,
    results: list[dict] | None = None,
) -> None:
    """Best-effort ``done`` / ``failed`` mark; never raises, a missing row is fine.

    Leaves ``attempts`` alone: whoever STARTS an attempt counts it, since this mark can be lost.
    """
    from primer.model.webhook_delivery import WebhookDelivery

    try:
        storage = storage_provider.get_storage(WebhookDelivery)
        row = await storage.get(delivery_id)
        if row is None:
            return
        updates: dict[str, Any] = {
            "status": "done" if ok else "failed",
            "completed_at": datetime.now(timezone.utc),
        }
        if fire_id is not None:
            updates["fire_id"] = fire_id
        if results is not None:
            updates["results"] = results
        await storage.update(row.model_copy(update=updates))
    except Exception:  # noqa: BLE001 -- advisory marking, never fatal
        logger.debug(
            "webhook delivery finalize failed for %s", delivery_id,
            exc_info=True,
        )


async def _record_fire(storage_provider: Any, delivery_id: str | None, fire_id: str | None) -> None:
    """Stamp ``fire_id`` on a still-``pending`` row, so recovery does not re-fire a held run that outlasts its grace.

    Guarded on ``pending``; best effort.
    """
    if delivery_id is None or fire_id is None:
        return
    from primer.model.webhook_delivery import WebhookDelivery

    try:
        await storage_provider.get_storage(WebhookDelivery).patch_if(
            delivery_id, {"fire_id": fire_id}, where={"status": ["pending"]},
        )
    except Exception:  # noqa: BLE001 -- advisory marking, never fatal
        logger.debug("webhook delivery fire record failed for %s", delivery_id, exc_info=True)


async def _finalize_hold(
    storage_provider: Any, delivery_id: str | None, held: HeldFire,
) -> None:
    """Write a completed hold's outcome onto its delivery row."""
    if delivery_id is None:
        return
    await _finalize_delivery(
        storage_provider,
        delivery_id,
        ok=not held.timed_out,
        fire_id=held.fire_result.fire_id if held.fire_result else None,
        results=held.results,
    )


async def _finalize_when_done(
    storage_provider: Any, delivery_id: str | None, hold_task: Any,
) -> None:
    """Record the result of a hold that outlived its wait cap (after the 202), so polling ends."""
    try:
        held = await hold_task
    except Exception:  # noqa: BLE001 - the response already went out
        logger.exception("webhook hold task failed for %s", delivery_id)
        if delivery_id is not None:
            await _finalize_delivery(storage_provider, delivery_id, ok=False)
        return
    await _finalize_hold(storage_provider, delivery_id, held)


async def _dispatch_webhook(
    trigger_id: str,
    extra_context: dict,
    storage_provider: Any,
    event_bus: Any,
    claim_engine: Any = None,
    scheduler: Any = None,
    workspace_registry: Any = None,
    *,
    delivery_id: str | None = None,
) -> None:
    """Fire the subscriptions of a received webhook and mark ``delivery_id`` done or failed; startup recovery re-runs
    this for a stale row.

    ``claim_engine``, ``scheduler`` and ``workspace_registry`` must be real for the fresh-session kinds, or
    ``create_session`` refuses.
    """
    ok = False
    try:
        dispatch_deps = DispatchDeps(
            storage_provider=storage_provider,
            claim_engine=claim_engine,
            scheduler=scheduler,
            workspace_registry=workspace_registry,
            event_bus=event_bus,
        )
        result = await fire_trigger(
            trigger_id=trigger_id,
            scheduled_for=None,
            deps=dispatch_deps,
            extra_context=extra_context,
        )
        await _record_fire(storage_provider, delivery_id, result.fire_id)
        logger.info(
            "webhook dispatched trigger=%s fire_id=%s dispatched=%d",
            trigger_id,
            result.fire_id,
            len(result.results),
        )
        ok = True
    except Exception:
        logger.exception("webhook dispatch failed for trigger %s", trigger_id)
    if delivery_id is not None:
        await _finalize_delivery(storage_provider, delivery_id, ok=ok)


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

webhooks_router = APIRouter(tags=["webhooks"])


@webhooks_router.post(
    "/v1/webhooks/{token}",
    status_code=202,
    summary="Receive an inbound webhook",
    # A JSON binding would re-encode the payload and invalidate its HMAC.
    # Keep bytes opaque; generated tools use the shared base64 transport.
    openapi_extra={
        "requestBody": {
            "required": False,
            "description": "Raw webhook bytes. Sign these exact bytes, before base64 encoding.",
            "content": {"application/octet-stream": {"schema": {
                "type": "string", "format": "binary",
            }}},
        },
        "parameters": [
            {"name": "X-Primer-Signature", "in": "header", "required": False,
             "description": "sha256=<hex> HMAC over \"<X-Primer-Timestamp>\\n<raw body>\" when the timestamp header is present, over the raw body otherwise; required when this trigger has an HMAC secret.",
             "schema": {"type": "string"}},
            {"name": "X-Primer-Timestamp", "in": "header", "required": False,
             "description": "Unix seconds inside the signature's 5 minute window; recommended (exact replays inside the window are refused).",
             "schema": {"type": "string"}},
            {"name": "query", "in": "query", "required": False,
             "style": "form", "explode": True,
             "description": "Webhook query parameters, delivered as webhook_query. Each property becomes a query parameter.",
             "schema": {"type": "object", "additionalProperties": {"type": "string"}}},
        ],
    },
    include_in_schema=True,
)
@route_tool(scoped_id="webhooks__receive_webhook", argument_overrides={
    "header.X-Primer-Signature": "signature",
    "header.X-Primer-Timestamp": "timestamp",
})
async def receive_webhook(
    token: str,
    request: Request,
    background_tasks: BackgroundTasks,
) -> dict:
    """Accept a webhook POST and dispatch the associated trigger's subscriptions.

    Returns 202 immediately; subscriptions are dispatched asynchronously.
    """
    # Rate limit
    if not _check_rate_limit(token):
        raise HTTPException(
            status_code=429,
            detail={"code": "rate_limited", "message": "Too many requests for this webhook"},
        )

    # Capped before and during the read.
    body = await _read_body_capped(request, _BODY_LIMIT_BYTES)

    # Resolve trigger by token
    sp = get_storage_provider(request)
    service_deps = ServiceDeps(storage_provider=sp)
    try:
        trigger = await get_trigger_by_webhook_token(token=token, deps=service_deps)
    except WebhookTokenNotFound:
        raise HTTPException(
            status_code=404,
            detail={"code": "webhook_not_found", "message": "No webhook found for this token"},
        )
    except Exception:
        logger.exception("webhook token lookup error")
        raise HTTPException(
            status_code=500,
            detail={"code": "internal_error", "message": "Internal error"},
        )
    # ``hmac_secret`` may be ``${secret:NAME}``: resolved only here, as the trigger's recorded referrer; a name it may
    # not use fails closed (503) before any compare.
    trigger = await resolve_row(
        trigger, getattr(request.app.state, "secret_provider", None),
        identity=await referrer_identity(
            trigger, getattr(request.app.state, "storage_provider", None), site="trigger webhook"
        ),
        site="trigger webhook",
    )

    # Enabled check
    if not trigger.enabled:
        raise HTTPException(
            status_code=403,
            detail={"code": "webhook_disabled", "message": "This webhook trigger is disabled"},
        )

    # Timestamped signatures are replay-protected; body-only ones pass only while ``legacy_body_hmac`` is True (new
    # triggers default to False).
    hmac_secret = trigger.config.hmac_secret
    if hmac_secret is not None:
        sig_header = request.headers.get("x-primer-signature")
        ts_header = request.headers.get("x-primer-timestamp")
        ok, code = _verify_webhook_signature(
            hmac_secret.get_secret_value(), body, sig_header, ts_header,
            trigger_id=trigger.id,
            legacy_body_only=trigger.config.legacy_body_hmac,
        )
        if not ok:
            raise HTTPException(
                status_code=401,
                detail={"code": code, "message": _SIGNATURE_REFUSAL_MESSAGES[code]},
            )
        # The check above is per process; the shared-store insert catches what another replica accepted.
        if ts_header is not None and not await _claim_signature(
            sp, trigger.id, hmac_secret.get_secret_value(), body, ts_header,
        ):
            raise HTTPException(
                status_code=401,
                detail={
                    "code": "replayed",
                    "message": _SIGNATURE_REFUSAL_MESSAGES["replayed"],
                },
            )

    # Build payload extras for the fire_context
    try:
        body_str = body.decode("utf-8", errors="replace")
    except Exception:
        body_str = ""

    fired_at = datetime.now(timezone.utc)
    # Unique per request: the bare ``fire_id`` collides for two events in one millisecond, and the loser would be
    # accepted but never dispatched.
    delivery_id = f"{make_fire_id(trigger.id, fired_at)}-{uuid4().hex[:8]}"

    extra_context = {
        "webhook_body": body_str,
        "webhook_headers": _filter_headers(dict(request.headers)),
        "webhook_query": dict(request.query_params),
        "webhook_method": request.method,
    }

    # Persist a ``pending`` row BEFORE the 202 so startup recovery can re-dispatch it: at-least-once, not idempotent (a
    # sender's retry fires again).
    # If the write fails, dispatch anyway.
    from primer.model.except_ import ConflictError
    from primer.model.webhook_delivery import WebhookDelivery

    delivery_persisted = False
    try:
        await sp.get_storage(WebhookDelivery).create(WebhookDelivery(
            id=delivery_id,
            trigger_id=trigger.id,
            extra_context=extra_context,
            status="pending",
            created_at=fired_at,
            # The queued task is attempt 1, counted before it runs so the recovery cap bounds a dispatch that keeps
            # killing the process.
            attempts=1,
        ))
        delivery_persisted = True
    except ConflictError:
        # Not expected; dispatch anyway, as an accepted 202 that never dispatches loses the delivery.
        logger.exception(
            "webhook delivery %s conflicted on create; dispatching without "
            "durability", delivery_id,
        )
    except Exception:
        logger.exception(
            "webhook delivery persist failed for %s; dispatching without "
            "durability", delivery_id,
        )

    # Resolve the engines HERE, where ``app.state`` is reachable, and pass them to the task: fresh-session subscriptions
    # need them.
    event_bus = get_event_bus(request)
    claim_engine = get_claim_engine(request)
    scheduler = getattr(request.app.state, "scheduler", None)
    workspace_registry = getattr(request.app.state, "workspace_registry", None)
    row_id = delivery_id if delivery_persisted else None

    if getattr(trigger.config, "interactive", False):
        # Interactive: hold the response. The hold is its own task, so past the wait cap it keeps running and a
        # BackgroundTask records the result.
        hold_task = asyncio.create_task(
            fire_and_hold(
                trigger_id=trigger.id,
                extra_context=extra_context,
                deps=DispatchDeps(
                    storage_provider=sp,
                    claim_engine=claim_engine,
                    scheduler=scheduler,
                    workspace_registry=workspace_registry,
                    event_bus=event_bus,
                ),
                workspace_registry=workspace_registry,
                wait_timeout=HOLD_MAX_SECONDS,
                on_fired=lambda result: _record_fire(sp, row_id, result.fire_id),
            ),
            name=f"webhook-hold-{delivery_id}",
        )
        cap = float(getattr(trigger.config, "wait_timeout_seconds", 60))
        done, _still_running = await asyncio.wait({hold_task}, timeout=cap)
        if hold_task in done:
            held = hold_task.result()
            await _finalize_hold(sp, row_id, held)
            if not held.timed_out:
                return JSONResponse(status_code=200, content={
                    "fire_id": (
                        held.fire_result.fire_id if held.fire_result else None
                    ),
                    "results": held.results,
                })
        else:
            background_tasks.add_task(
                _finalize_when_done, sp, row_id, hold_task,
            )
        return JSONResponse(status_code=202, content={
            "delivery_id": delivery_id, "status": "pending",
        })

    background_tasks.add_task(
        _dispatch_webhook,
        trigger.id,
        extra_context,
        sp,
        event_bus,
        claim_engine,
        scheduler,
        workspace_registry,
        delivery_id=row_id,
    )

    return {"delivery_id": delivery_id, "status": "accepted"}


@webhooks_router.get(
    "/v1/webhooks/{token}/deliveries/{delivery_id}",
    summary="Poll one webhook delivery for its result",
    include_in_schema=True,
)
@route_tool(scoped_id="webhooks__get_webhook_delivery")
async def get_webhook_delivery(
    token: str,
    delivery_id: str,
    request: Request,
) -> dict:
    """Return a delivery's status and, once complete, its run results.

    Same capability token and same per-token rate-limit bucket as the POST
    (S6 section 4), so a caller that received a 202 can finish the exchange
    with the credentials it already has.
    """
    if not _check_rate_limit(token):
        raise HTTPException(
            status_code=429,
            detail={
                "code": "rate_limited",
                "message": "Too many requests for this webhook",
            },
        )
    sp = get_storage_provider(request)
    try:
        trigger = await get_trigger_by_webhook_token(
            token=token, deps=ServiceDeps(storage_provider=sp),
        )
    except WebhookTokenNotFound:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "webhook_not_found",
                "message": "No webhook found for this token",
            },
        )
    from primer.model.webhook_delivery import WebhookDelivery

    row = await sp.get_storage(WebhookDelivery).get(delivery_id)
    if row is None or row.trigger_id != trigger.id:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "delivery_not_found",
                "message": "No delivery found for this webhook",
            },
        )
    return {
        "delivery_id": row.id,
        "status": row.status,
        "fire_id": row.fire_id,
        "results": row.results or [],
    }


__all__ = ["webhooks_router"]
