"""``wait_for_event``: park the agent's turn until an event on the platform log passes a filter.

The subscription's cursor is pinned to the log head when it is created, so nothing appended later is missed; the
dispatcher holds delivery until the park is visible, and later collects an orphaned subscription (a timed-out,
cancelled or superseded wait).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any
from uuid import uuid4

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
from primer.session.waits import answering_repeat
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
            "Optional. Give up after this long; the tool then returns "
            "{timed_out: true}. Without it the subscription lasts until the "
            "event comes or it is cancelled."
        ),
    )
    repeat: bool = Field(
        default=False,
        description=(
            "Stay after an event and send one message for every match, until "
            "cancel_wait ends it or the timeout runs out. The session's own "
            "events never wake it, except canvas.event. Not inside a graph node."
        ),
    )
    description: str | None = Field(
        default=None,
        max_length=200,
        pattern=r"^[^\r\n]*$",
        description="One line saying what this is for, shown to people in the console.",
    )


_NOT_ADMIN = "this run's principal is not an admin, so "


def _non_admin_refusal(ctx: ToolContext, args: _WaitForEventArgs) -> str | None:
    """Why this run may not make this wait (the ``forbidden`` message), or ``None``; always ``None`` for an admin.

    A non-admin (``run_principal`` under the role floor: no initiator is not an admin, the system principal is) may
    wait only on kinds ``GET /v1/events`` shows it, and may pass no ``expr`` and no ``regex`` matcher (they run in the
    shared dispatcher loop, where one bad pattern stalls every subscription). A wait that can match ``canvas.*`` must
    name the run's OWN workspace or session with ``eq``, and may not match on what a user entered (``reads_input``):
    whether it wakes would reveal it.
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


async def _names_own_or_readable(storage_provider: "StorageProvider", ctx: ToolContext, fields: list[FieldMatcher]) -> bool:
    """Whether an ``eq`` match names the run's own children, or a session its person can read now."""
    for matcher in fields:
        if matcher.op != "eq":
            continue
        if matcher.path in ("parent_session_id", "payload.parent_session_id") and matcher.value == ctx.session_id:
            return True
        if matcher.path == "session_id":
            try:
                await require_session(storage_provider, person_for_tool(ctx), matcher.value, AccessLevel.READ)
                return True
            except (NotFoundError, AccessDeniedError):
                continue
    return False


def make_wait_for_event_handler(storage_provider: "StorageProvider"):
    # Here, not in the handler: a cancel can reach a process (after a restart) that has not run it.
    _remember_storage(storage_provider)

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
        from primer.graph._node_identity import current_graph_node_id      # lazy: primer.graph imports the toolsets at package init

        node_id = current_graph_node_id()
        if args.repeat and node_id is not None:
            return _err(
                "repeat is not available inside a graph node: a node waits in place and takes one answer only",
                error_type="unsupported-surface",
            )
        # The head is read BEFORE the session: a session that ends in between leaves its event above the cursor.
        # Nothing earlier replays, and an event that commits late with a lower id is not skipped.
        store = storage_provider.get_event_store()
        head = await stable_head(store)
        # A wait has no time limit of its own, so one for the end or the reply of a session that has ended, cannot end or
        # is not there would last for ever: answer it now. A session the run may not read reads as missing.
        if {"session.ended", "session.replied"} & set(args.event_types):
            target = next(
                (m.value for m in args.fields or [] if m.path == "session_id" and m.op == "eq" and m.value),
                None,
            )
            if target is not None:
                try:
                    session = await require_session(storage_provider, person_for_tool(ctx), target, AccessLevel.READ)
                except (NotFoundError, AccessDeniedError):
                    return _err(f"Session {target!r} does not exist", error_type="not-found")
                if session.status is SessionStatus.ENDED and not args.repeat:
                    return _ok({"already_ended": True, "session_id": session.id, "ended_reason": session.ended_reason})
                if args.event_types == ["session.ended"] and not session_is_autonomous(session):
                    return _err(
                        f"session {session.id} is interactive and never ends by itself: "
                        "wait on session.replied to see its next reply",
                        error_type="validation-error",
                    )
        try:
            validate_filter_expr(args.expr)
        except ValueError as exc:
            return _err(str(exc), error_type="validation-error")
        for matcher in args.fields or []:
            if matcher.op == "regex":
                # The engine that matches it, at most 1000 characters.
                try:
                    check_field_regex(matcher.value)
                except UserRegexError as exc:
                    return _err(
                        f"invalid regex {matcher.value[:200]!r}: {exc}",
                        error_type="validation-error",
                    )

        # A non-admin's subscription is pinned to a workspace the run's person can read: its own ``eq`` matcher on
        # ``workspace_id``, else the run's workspace. One on its own children, or on a session it can read now, is not:
        # they may live in any workspace. The dispatcher judges the person again on the workspace of every event.
        fields = list(args.fields or [])
        if not _role_allows(run_principal(ctx), "admin"):
            pin = next(
                (
                    matcher for matcher in fields
                    if matcher.path == "workspace_id" and matcher.op == "eq" and matcher.value
                ),
                None,
            )
            if pin is None and not await _names_own_or_readable(storage_provider, ctx, fields):
                if not ctx.workspace_id:
                    return _err(
                        _NOT_ADMIN + "it may only wait on events from workspaces it can read, "
                        "and this run names no workspace",
                        error_type="forbidden",
                    )
                fields.append(
                    FieldMatcher(path="workspace_id", op="eq", value=ctx.workspace_id)
                )
            elif pin is not None and await workspace_level(storage_provider, person_for_tool(ctx), pin.value) is None:
                # A missing workspace and an unreadable one answer alike: the refusal reveals no existence.
                return _err(
                    _NOT_ADMIN + "it may only wait on events from workspaces it can read; "
                    "the workspace this wait names is not readable by this run",
                    error_type="forbidden",
                )

        if args.repeat:
            # Before anything is stored, like every refusal here.
            written = [matcher.model_dump(mode="json") for matcher in args.fields or []]
            other = await answering_repeat(storage_provider, ctx.session_id, written)
            if other is not None:
                return _err(
                    f"{other} already has a repeating subscription on this session: the two would wake each other "
                    "for ever. Wait once each round (without repeat), or have it cancel its subscription first.",
                    error_type="conflict",
                )

        # fan-out siblings may share a raw tool_call_id
        event_key = scoped_event_key("evwait", ctx, node_id)
        if args.repeat:
            # A provider reuses call ids across turns, and two standing waits on one key would fire on each other's events.
            event_key = f"{event_key}:{uuid4().hex}"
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
                one_shot=not args.repeat,
            ),
            managed_by="system",
        )
        subs = storage_provider.get_storage(EventSubscription)
        # Cursor first: a row without one starts at the dispatcher's current head, past events made in between.
        await store.set_cursor(subscription.id, head)
        created = await subs.create(subscription)
        return Yielded(
            tool_name="",  # stamped by the provider
            event_key=event_key,
            timeout=args.timeout_seconds,
            resume_metadata={
                "subscription_id": created.id,
                "event_types": args.event_types,
                # What the list of subscriptions says: the matches the caller wrote, not the ones the platform pins.
                "matches": [matcher.model_dump(mode="json") for matcher in args.fields or []],
                "has_rule": args.expr is not None,
                "repeat": args.repeat,
                "description": args.description,
            },
        )

    return _wait_for_event_handler


def wait_for_event_resume(
    yield_metadata: dict[str, Any],
    event_payload: Any,
    ctx: Any,
) -> ToolCallResult:
    """Format the woken park's result.

    The payload is the event envelope, already masked and without a canvas event's input, or a synthetic YieldTimeout /
    YieldCancelled (``timed_out`` / ``cancelled``), or ``{gone, session_id}`` for a deleted session. No storage here:
    the hook is module-level.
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
    if isinstance(event_payload, dict) and event_payload.get("gone"):
        return _ok({"gone": True, "session_id": event_payload.get("session_id")})
    # Masked and stripped again, so the transcript never holds a stored secret or another session's input, even
    # from a wake by another path.
    if isinstance(event_payload, dict) and "payload" in event_payload:
        event_payload = {
            **event_payload,
            "payload": redact_payload(payload_without_input(
                event_payload.get("event_type"), event_payload["payload"],
            )),
        }
    return _ok({"event": event_payload})


from primer.worker.yield_resume_registry import ResumeContext, register_resume_hook  # noqa: E402

# The resume hook gets no provider, so building a handler remembers the storage here (one per process; a test that
# builds several uses the last).
_storage_provider: "StorageProvider | None" = None


def _remember_storage(storage_provider: "StorageProvider") -> None:
    global _storage_provider
    _storage_provider = storage_provider


async def _resume_and_clean_up(yield_metadata: dict[str, Any], event_payload: Any, rctx: ResumeContext) -> ToolCallResult:
    """:func:`wait_for_event_resume`, then delete the subscription and cursor left behind by a wait that timed out, was
    cancelled or lost its session.

    Best effort (a failed delete is logged, never a failed resume); without it the dispatcher would read an
    unmatched one-shot on every tick.
    """
    from primer.model.yield_ import YieldCancelled, YieldTimeout

    result = wait_for_event_resume(yield_metadata, event_payload, rctx)
    subscription_id = yield_metadata.get("subscription_id")
    over = isinstance(event_payload, (YieldTimeout, YieldCancelled)) or (isinstance(event_payload, dict) and event_payload.get("gone"))
    if over and subscription_id and _storage_provider is not None:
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
