"""``wait_for_event``: park the agent's turn on the platform event log.

The handler creates a one-shot :class:`EventSubscription` with a
``session_wake`` sink and yields; the leader-elected dispatcher
matches the next event that passes the filter, publishes the park's
event key on the wake bus with the event envelope as payload, and the
normal yield-resume machinery delivers it as the tool result.

Missed-event safety: the subscription's cursor is pinned to the log
head at CREATE time, so anything appended after this call is
considered even if it lands before the worker finishes writing the
park row (the dispatcher holds delivery until the park is visible).
On timeout or cancel the orphaned subscription is garbage-collected
by the dispatcher the next time a matching event arrives and the
session is no longer parked on the key, or waits on it under ANOTHER
subscription (a later ``wait_for_event`` under the same tool_call_id:
the park's entry names the subscription that tool call created, and
the orphan delivers nothing into it).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, ValidationError

from primer.access.person import person_for_tool
from primer.access.workspaces import require_session, workspace_level
from primer.agent.inner_dispatch import run_principal
from primer.authz import _role_allows
from primer.common.user_regex import UserRegexError
from primer.events.filters import check_field_regex, validate_filter_expr
from primer.events.redaction import redact_payload
from primer.events.stable_head import stable_head
from primer.events.visibility import (
    SCOPE_PATHS,
    input_glob,
    needs_scope,
    payload_without_input,
    reads_input,
    user_safe_glob,
    user_safe_kinds,
)
from primer.model.access import AccessLevel
from primer.model.event import (
    EventFilter,
    EventSubscription,
    FieldMatcher,
    SessionWakeSink,
)
from primer.model.chat import ToolCallResult
from primer.model.except_ import AccessDeniedError, NotFoundError
from primer.model.workspace_session import SessionStatus
from primer.model.yield_ import ToolContext, Yielded, scoped_event_key
from primer.session.autonomy import session_is_autonomous
from primer.toolset._helpers import err as _err, ok as _ok
from primer.toolset._system_common import _err_from_validation

if TYPE_CHECKING:
    from primer.int.storage_provider import StorageProvider

logger = logging.getLogger(__name__)


class _WaitForEventArgs(BaseModel):
    """Filter for the event to wait on (three tiers, all optional)."""

    event_types: list[str] = Field(
        ...,
        min_length=1,
        description=(
            "Event-type globs to wake on, e.g. "
            '["session.ended"] or ["session.*"]. A run whose '
            "principal is not an admin may name only the kinds the event "
            "feed shows a non-admin (see the tool description)."
        ),
    )
    fields: list[FieldMatcher] | None = Field(
        default=None,
        description=(
            "Structural conditions, each {path, op: eq|prefix|regex, "
            "value}; paths resolve into the envelope then the payload "
            '(e.g. "payload.collection_id"). The regex op is for admin '
            "runs only."
        ),
    )
    expr: str | None = Field(
        default=None,
        description=(
            "Optional rego module (package primer.event_filter, boolean "
            "`match` rule) evaluated with the event as input. References "
            "to the opa package are refused. Admin runs only."
        ),
    )
    timeout_seconds: float | None = Field(
        default=None,
        gt=0,
        description=(
            "Give up after this long; the tool then returns "
            "{timed_out: true}. Default: the global yield cap."
        ),
    )


_NOT_ADMIN = "this run's principal is not an admin, so "


def _non_admin_refusal(ctx: ToolContext, args: _WaitForEventArgs) -> str | None:
    """Why this run may not make this wait (the ``forbidden`` message), or ``None``: always ``None`` for an admin.

    The tool is role user (pivot P1). A run whose principal is not an admin (``run_principal`` under the role floor's own predicate: a
    context with no initiator is not an admin, the system principal is) is held to these limits, checked in this order:

    * the kinds: the event that wakes the wait becomes the run's tool result, so it may wait only on what ``GET /v1/events`` shows a
      non-admin (``primer.events.visibility``, the feed's own rule; a glob that could match a hidden kind is refused too);
    * no ``expr``: the dispatcher evaluates the rego module server-side; every expr is also checked separately for references to the
      host ``opa`` package, including for an admin;
    * no ``regex`` field matcher: patterns run in the shared, leader-elected dispatcher loop, so a catastrophic one stalls every
      subscription. ``eq`` and ``prefix`` stay open;
    * a scope on a canvas wait: a ``canvas.*`` event carries what a user entered (a value, Html emit data, who did it), so a wait whose
      kinds can match one must name the run's OWN workspace or session with an ``eq`` matcher on ``workspace_id`` or ``session_id``
      (audit G8-08); without it, or with another workspace's or session's id, a user-role run would wake on a canvas that is not its own;
    * no matcher on the input of a canvas event: the event that wakes a wait reaches the run without its ``value`` and ``data``
      (``primer.events.visibility.INPUT_KEYS``; the default workspace is shared, so a workspace-scoped wait can wake on another user's
      click), and an ``eq`` or ``prefix`` matcher on them (or on the whole payload) would tell the run what was entered by whether it
      wakes (``reads_input``). An admin's matchers are not limited.
    """
    if _role_allows(run_principal(ctx), "admin"):
        return None
    hidden = [glob for glob in args.event_types if not user_safe_glob(glob)]
    if hidden:
        return (
            _NOT_ADMIN + "it may wait only on the event kinds the event feed shows a non-admin ("
            + ", ".join(user_safe_kinds()) + "); refused: " + ", ".join(repr(glob) for glob in hidden)
        )
    if args.expr is not None:
        return _NOT_ADMIN + "it may not pass an expr (a rego module the platform evaluates); filter with fields matchers instead"
    regex = [matcher.path for matcher in args.fields or [] if matcher.op == "regex"]
    if regex:
        return (
            _NOT_ADMIN + "its fields matchers may use only the eq and prefix ops; refused regex on: "
            + ", ".join(repr(path) for path in regex)
        )
    unscoped = [glob for glob in args.event_types if needs_scope(glob)]
    own = {"workspace_id": ctx.workspace_id, "session_id": ctx.session_id}
    scoped = any(
        matcher.op == "eq" and matcher.path in SCOPE_PATHS and matcher.value and matcher.value == own[matcher.path]
        for matcher in args.fields or []
    )
    if unscoped and not scoped:
        return (
            _NOT_ADMIN + "a wait on canvas events must name this run's own workspace or session: add a fields matcher "
            "{path: workspace_id or session_id, op: eq, value: this run's own id}; refused: " + ", ".join(repr(glob) for glob in unscoped)
        )
    if any(input_glob(glob) for glob in args.event_types):
        reading = [matcher.path for matcher in args.fields or [] if reads_input(matcher.path)]
        if reading:
            return (
                _NOT_ADMIN + "a wait on canvas.event may not match on what a user entered (the payload's value or data, or the whole "
                "payload): the event reaches this run without them; refused: " + ", ".join(repr(path) for path in reading)
            )
    return None


def make_wait_for_event_handler(storage_provider: "StorageProvider"):
    async def _wait_for_event_handler(
        arguments: dict[str, Any],
        *,
        ctx: ToolContext,
    ) -> ToolCallResult | Yielded:
        try:
            args = _WaitForEventArgs.model_validate(arguments)
        except ValidationError as exc:
            return _err_from_validation(exc)
        if ctx is None or not ctx.session_id:
            return _err(
                "wait_for_event needs a workspace session to park; it is "
                "not available on this surface",
                error_type="unsupported-surface",
            )
        # Before anything is stored: a refused wait leaves no subscription for the dispatcher to evaluate.
        refusal = _non_admin_refusal(ctx, args)
        if refusal is not None:
            return _err(refusal, error_type="forbidden")
        # A wait whose only wake is one session's end, matched on a session
        # that cannot end, would park until its timeout for nothing: refuse
        # it here, naming the event that CAN wake it. The session is read
        # through the caller's person (a missing one, or one the caller may
        # not read, is left to today's behaviour: the dispatcher re-checks
        # access at delivery).
        if args.event_types == ["session.ended"]:
            target = next(
                (m.value for m in args.fields or [] if m.path == "session_id" and m.op == "eq" and m.value),
                None,
            )
            if target is not None:
                try:
                    target_session = await require_session(storage_provider, person_for_tool(ctx), target, AccessLevel.READ)
                except (NotFoundError, AccessDeniedError):
                    target_session = None
                if (
                    target_session is not None
                    and not session_is_autonomous(target_session)
                    and target_session.status is not SessionStatus.ENDED
                ):
                    return _err(
                        f"session {target_session.id} is interactive and never ends by itself: "
                        "wait on session.replied to see its next reply",
                        error_type="validation-error",
                    )
        try:
            validate_filter_expr(args.expr)
        except ValueError as exc:
            return _err(str(exc), error_type="validation-error")
        for matcher in args.fields or []:
            if matcher.op == "regex":
                # The engine that matches it, at most 1000 characters (G6-11).
                try:
                    check_field_regex(matcher.value)
                except UserRegexError as exc:
                    return _err(
                        f"invalid regex {matcher.value[:200]!r}: {exc}",
                        error_type="validation-error",
                    )

        # A non-admin's subscription is pinned to workspaces the run's
        # person can read (access-control Phase 2, Task 7): an existing
        # eq matcher on workspace_id must name one, otherwise the run's
        # own workspace is pinned. Workspace-less events (session.wake
        # among them) then never match, because a missing path never
        # matches; the dispatcher re-checks the level at delivery, so a
        # revoked grant stops the wake there.
        fields = list(args.fields or [])
        if not _role_allows(run_principal(ctx), "admin"):
            pin = next(
                (
                    matcher for matcher in fields
                    if matcher.path == "workspace_id" and matcher.op == "eq" and matcher.value
                ),
                None,
            )
            if pin is None:
                if not ctx.workspace_id:
                    return _err(
                        _NOT_ADMIN + "it may only wait on events from workspaces it can read, "
                        "and this run names no workspace",
                        error_type="forbidden",
                    )
                fields.append(
                    FieldMatcher(path="workspace_id", op="eq", value=ctx.workspace_id)
                )
            elif await workspace_level(storage_provider, person_for_tool(ctx), pin.value) is None:
                # A missing workspace and one the person holds no level on
                # answer alike: the refusal names no existence (spec 9).
                return _err(
                    _NOT_ADMIN + "it may only wait on events from workspaces it can read; "
                    "the workspace this wait names is not readable by this run",
                    error_type="forbidden",
                )

        from primer.graph._node_identity import current_graph_node_id      # lazy: primer.graph imports the toolsets at package init

        event_key = scoped_event_key("evwait", ctx, current_graph_node_id())     # fan-out siblings may share a raw tool_call_id (GS-33)
        _remember_storage(storage_provider)
        subscription = EventSubscription(
            description=(
                f"wait_for_event park for session {ctx.session_id}"
            ),
            filter=EventFilter(
                event_types=args.event_types,
                fields=fields,
                expr=args.expr,
            ),
            sink=SessionWakeSink(
                event_key=event_key,
                session_id=ctx.session_id,
            ),
            managed_by="system",
        )
        subs = storage_provider.get_storage(EventSubscription)
        created = await subs.create(subscription)
        store = storage_provider.get_event_store()
        # Pin the cursor at the stable head (see primer.events.stable_head): everything after this call is in scope, nothing before it replays,
        # and an event whose transaction commits a moment later with a lower id is not skipped (GS-34).
        await store.set_cursor(created.id, await stable_head(store))
        return Yielded(
            tool_name="",  # stamped by the provider
            event_key=event_key,
            timeout=args.timeout_seconds,
            resume_metadata={
                "subscription_id": created.id,
                "event_types": args.event_types,
            },
        )

    return _wait_for_event_handler


def wait_for_event_resume(
    yield_metadata: dict[str, Any],
    event_payload: Any,
    ctx: Any,
) -> ToolCallResult:
    """Format the woken park's result.

    The dispatcher delivered the full event envelope as the bus
    payload, with stored secrets masked (``redact_payload``, the same
    masking GET /v1/events applies) and a canvas.event's ``value`` and
    ``data`` already removed, whoever waits (the input never leaves the
    session it belongs to; ``primer.events.visibility``); synthetic
    YieldTimeout / YieldCancelled payloads surface
    as {timed_out} / {cancelled}. The one-shot subscription is deleted
    by the dispatcher on delivery; a timed-out or cancelled park's
    subscription is garbage-collected by the dispatcher later, so the
    hook stays storage-free (module-level, one registration).
    """
    from primer.model.yield_ import YieldCancelled, YieldTimeout

    if isinstance(event_payload, YieldTimeout):
        return _ok({
            "timed_out": True,
            "elapsed_seconds": event_payload.elapsed_seconds,
            "event_types": yield_metadata.get("event_types"),
        })
    if isinstance(event_payload, YieldCancelled):
        return _ok({
            "cancelled": True,
            "cancel_reason": event_payload.reason,
        })
    # The dispatcher already publishes a redacted envelope without a
    # canvas.event's input; mask and remove again here so the agent's
    # transcript never holds a stored secret (SEC-04) or another session's
    # input (audit G8-08) even if a wake reaches this hook by another path.
    if isinstance(event_payload, dict) and "payload" in event_payload:
        event_payload = {
            **event_payload,
            "payload": redact_payload(payload_without_input(
                event_payload.get("event_type"), event_payload["payload"],
            )),
        }
    return _ok({"event": event_payload})


from primer.worker.yield_resume_registry import ResumeContext, register_resume_hook  # noqa: E402

# The resume hook is module-level and gets no provider, so the storage a wait's subscription lives in is remembered when a handler is built (one in
# process; a test that builds several uses the last).
_storage_provider: "StorageProvider | None" = None


def _remember_storage(storage_provider: "StorageProvider") -> None:
    global _storage_provider
    _storage_provider = storage_provider


async def _resume_and_clean_up(yield_metadata: dict[str, Any], event_payload: Any, rctx: ResumeContext) -> ToolCallResult:
    """:func:`wait_for_event_resume`, then, for a park that timed out or was cancelled, delete the subscription (and cursor) it left behind.

    The dispatcher deletes a one-shot when it delivers; a wait nothing ever matches would otherwise stay in the list it reads on every tick
    (GS-13). Best effort: a failed delete is logged, never a failed resume.
    """
    from primer.model.yield_ import YieldCancelled, YieldTimeout

    result = wait_for_event_resume(yield_metadata, event_payload, rctx)
    subscription_id = yield_metadata.get("subscription_id")
    if isinstance(event_payload, (YieldTimeout, YieldCancelled)) and subscription_id and _storage_provider is not None:
        try:
            await _storage_provider.get_storage(EventSubscription).delete(subscription_id)
        except NotFoundError:
            pass
        except Exception:  # noqa: BLE001 - the dispatcher still collects an orphan one-shot
            logger.warning("wait_for_event: subscription %s could not be removed", subscription_id, exc_info=True)
        try:
            await _storage_provider.get_event_store().delete_cursor(subscription_id)
        except Exception:  # noqa: BLE001 - a cursor with no subscription is harmless
            logger.warning("wait_for_event: the cursor of subscription %s could not be removed", subscription_id, exc_info=True)
    return result


register_resume_hook("wait_for_event", _resume_and_clean_up)


__all__ = [
    "make_wait_for_event_handler",
    "wait_for_event_resume",
    "_WaitForEventArgs",
]
