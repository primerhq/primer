"""Dispatcher registry and shared types: one dispatcher per subscription kind, self-registered by :func:`register` at import."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from pydantic import BaseModel

from primer.model.except_ import ConfigError
from primer.model.storage import CursorPage, Op
from primer.model.trigger import Subscription, TriggerKind
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.storage.q import Q


#: How long a never-run session may hold a ``parallelism="skip"`` subscription closed: a lost first claim leaves the row at
#: ``turn_no == 0`` forever, wedging the subscription.
SKIP_GATE_START_GRACE = timedelta(minutes=10)


class SubscriptionDispatchResult(BaseModel):
    """Result envelope returned by every dispatcher.

    ``ok`` is ``True`` for both happy-path delivery AND for skips that
    were a deliberate no-op (e.g. ``parallelism="skip"`` with a busy
    target). ``skipped`` distinguishes those two cases. ``error_code``
    is a short machine-readable token (see the per-dispatcher list in
    the spec); ``error_message`` is the human-readable refinement.
    ``artefact_id`` carries the id of whatever the dispatcher created
    (a chat message, a workspace session, ...).
    """

    ok: bool
    skipped: bool = False
    error_code: str | None = None
    error_message: str | None = None
    artefact_id: str | None = None


@dataclass(frozen=True, slots=True)
class TriggerFireMetadata:
    """The trigger row's classification at fire entry; grants no access and is unaffected by later edits or payloads."""

    trigger_id: str
    kind: TriggerKind
    interactive: bool


@dataclass
class DispatchDeps:
    """Collaborators of the dispatchers.

    ``claim_engine`` is required: with None a fresh session flips to RUNNING with no claimer and hangs. ``scheduler`` is optional
    (the claim upsert wakes the worker); ``workspace_registry`` and ``event_bus`` matter only to the dispatchers that use them.
    """

    storage_provider: Any
    claim_engine: Any
    scheduler: Any | None = None
    workspace_registry: Any | None = None
    event_bus: Any | None = None
    # fire_trigger supplies an isolated bundle per subscriber. Direct/legacy
    # dispatcher callers have no trusted classification, rather than False.
    fire_metadata: TriggerFireMetadata | None = None
    # Set by the channel router only: whether the answers of the session this subscription starts are posted. The router's
    # takes the fire's results so far first; fire_trigger binds them, so a dispatcher passes the subscription alone.
    posts_answers: Callable[..., bool] | None = None

    def require_fire_metadata(self, trigger_id: str) -> TriggerFireMetadata:
        if self.fire_metadata is None or self.fire_metadata.trigger_id != trigger_id:
            raise ConfigError("fresh-session dispatch requires matching trigger fire metadata")
        return self.fire_metadata


class Dispatcher(Protocol):
    """Structural type for subscription dispatchers."""

    async def dispatch(
        self,
        sub: Subscription,
        *,
        rendered_payload: str,
        fire_context: dict,
        fire_id: str,
        deps: DispatchDeps,
    ) -> SubscriptionDispatchResult: ...


DISPATCHERS: dict[str, Dispatcher] = {}


def register(kind: str, dispatcher: Dispatcher) -> None:
    """Register a dispatcher under ``kind`` (modules call this at import)."""
    DISPATCHERS[kind] = dispatcher


def get_dispatcher(kind: str) -> Dispatcher:
    """The dispatcher for ``kind``; ``KeyError`` if unknown."""
    if kind not in DISPATCHERS:
        raise KeyError(f"unknown subscription kind: {kind!r}")
    return DISPATCHERS[kind]


def session_holds_skip_gate(
    session: WorkspaceSession, *, now: datetime | None = None,
) -> bool:
    """Whether ``session`` still blocks a ``parallelism="skip"`` subscription.

    Never if ENDED or cancel-requested. Always if parked (a park does not bump ``turn_no``), so a run that waits for a
    person holds back the next one until somebody decides; or ``turn_no >= 1`` (a long turn must not get a second session
    beside it). At ``turn_no == 0`` only within :data:`SKIP_GATE_START_GRACE`.
    """
    if session.status == SessionStatus.ENDED:
        return False
    if session.cancel_requested:
        return False
    if session.turn_no > 0:
        return True
    if session.parked_status is not None:
        return True
    ref = session.started_at or session.created_at
    if ref is None:  # defensive: unset clock -> treat as live rather than fire twice
        return True
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - ref) < SKIP_GATE_START_GRACE


async def check_subscription_busy(
    sub: Subscription,
    deps: DispatchDeps,
    *,
    fire_context: dict | None = None,
) -> SubscriptionDispatchResult | None:
    """A ``skipped`` result if a live session of ``sub`` holds the skip gate, else ``None``.

    A fire carrying a channel event is exempt: it reaches a fresh subscriber only when the thread has no session, and skipping
    would drop the first message of a new thread.
    """
    if fire_context is not None and fire_context.get("event") is not None:
        return None
    sessions = deps.storage_provider.get_storage(WorkspaceSession)
    # Only the live candidates, all of them: an ended run never holds the gate, and a subscription's ended runs pile up past any one
    # page, with its live run's random id sorting anywhere among them.
    predicate = (
        Q(WorkspaceSession)
        .where_op("metadata.subscription_id", Op.EQ, sub.id)
        .where_op("status", Op.NE, SessionStatus.ENDED.value)
        .build()
    )
    cursor: str | None = None
    while True:
        page = await sessions.find(predicate, CursorPage(cursor=cursor, length=200))
        for s in page.items:
            if session_holds_skip_gate(s):
                return SubscriptionDispatchResult(
                    ok=True,
                    skipped=True,
                    error_code="skipped_subscription_busy",
                    error_message=f"session {s.id!r} still in-flight",
                )
        if page.next_cursor is None or page.next_cursor == cursor:
            return None
        cursor = page.next_cursor


__all__ = [
    "DISPATCHERS",
    "SKIP_GATE_START_GRACE",
    "DispatchDeps",
    "Dispatcher",
    "SubscriptionDispatchResult",
    "TriggerFireMetadata",
    "check_subscription_busy",
    "get_dispatcher",
    "register",
    "session_holds_skip_gate",
]
