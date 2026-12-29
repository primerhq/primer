"""resume_failed: restart the sessions that ended because something failed, without adding a message to them.

The restart is the console's Restart with no text. Cancelled, finished, paused and working sessions are left alone.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from primer.model.except_ import ConflictError, NotFoundError
from primer.model.external_tool import ExternalToolCall
from primer.model.principal import PrincipalRef, person_ref
from primer.model.storage import CursorPage
from primer.model.trigger import Subscription
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.session.children import descendants
from primer.session.enqueue import SessionWakeDeps
from primer.session.external_tools import cancel_pending_external
from primer.session.reset import SessionResetDeps, restart_session
from primer.storage.q import Q
from primer.trigger.owner import OWNER_UNRESOLVABLE, principal_for_fire, refuse_steer_above_fire, unresolvable_subscription_owner
from primer.trigger.reach import TARGET_OUT_OF_REACH, owner_holds_full, refuse_fire_out_of_reach
from primer.trigger.subscribers import DispatchDeps, SubscriptionDispatchResult, register

logger = logging.getLogger(__name__)

_PAGE = 200
#: A session whose workspace was lost can be restarted once that workspace runs again; until then the restart refuses.
_FAILED_REASONS = ("failed", "workspace_lost")


@dataclass
class _Tally:
    """What became of the failed sessions one fire found: ids that run again, and why each other one does not."""

    resumed: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)    # access or rank
    not_ready: list[str] = field(default_factory=list)  # changed since it was read, or its workspace is still gone
    broke: list[str] = field(default_factory=list)


class ResumeFailedDispatcher:
    """Dispatcher for ``resume_failed`` subscriptions."""

    kind = "resume_failed"

    async def dispatch(
        self,
        sub: Subscription,
        *,
        rendered_payload: str,
        fire_context: dict,
        fire_id: str,
        deps: DispatchDeps,
    ) -> SubscriptionDispatchResult:
        out_of_reach = await refuse_fire_out_of_reach(sub, deps.storage_provider)
        if out_of_reach is not None:
            return SubscriptionDispatchResult(ok=False, error_code=TARGET_OUT_OF_REACH, error_message=out_of_reach)
        gone = await unresolvable_subscription_owner(sub, deps.storage_provider)
        if gone is not None:
            return SubscriptionDispatchResult(ok=False, error_code=OWNER_UNRESOLVABLE, error_message=gone)
        if deps.workspace_registry is None:
            return SubscriptionDispatchResult(
                ok=False, error_code="dispatch_failed", error_message="resume_failed requires a workspace_registry to reopen a session",
            )
        # All are found before any is restarted: a restart changes what the search returns.
        failed = await _failed_sessions(sub, deps)
        if failed is None:
            return SubscriptionDispatchResult(
                ok=True, skipped=True, error_code="skipped_session_missing",
                error_message=f"session {sub.config.session_id!r} no longer exists",
            )
        return _result(sub, await _resume_all(sub, failed, deps))


def _is_failed(row: WorkspaceSession) -> bool:
    return row.status == SessionStatus.ENDED and row.ended_reason in _FAILED_REASONS


async def _failed_sessions(sub: Subscription, deps: DispatchDeps) -> list[WorkspaceSession] | None:
    """The failed sessions of the target, a parent before its children, or None when the named session is gone."""
    storage = deps.storage_provider.get_storage(WorkspaceSession)
    if sub.config.session_id is not None:
        root = await storage.get(sub.config.session_id)
        if root is None:
            return None
        return [row for row in (root, *await descendants(deps.storage_provider, root.id)) if _is_failed(row)]
    query = (
        Q(WorkspaceSession).where("workspace_id", sub.config.workspace_id).where("status", SessionStatus.ENDED.value)
        .where_in("ended_reason", _FAILED_REASONS).build()
    )
    found: list[WorkspaceSession] = []
    cursor: str | None = None
    while True:
        page = await storage.find(query, CursorPage(cursor=cursor, length=_PAGE))
        found.extend(page.items)
        cursor = page.next_cursor
        if cursor is None:
            return sorted(found, key=lambda row: row.created_at)  # a parent is older than its children


async def _resume_all(sub: Subscription, failed: list[WorkspaceSession], deps: DispatchDeps) -> _Tally:
    tally = _Tally()
    by = person_ref(await principal_for_fire(sub, deps.storage_provider))
    full: dict[str, bool] = {}
    for row in failed:
        # The sessions below the target may run in other workspaces.
        if row.workspace_id not in full:
            full[row.workspace_id] = await owner_holds_full(sub, deps.storage_provider, row.workspace_id)
        reason = (
            await refuse_steer_above_fire(sub, row, deps.storage_provider) if full[row.workspace_id]
            else f"the owner of this subscription holds no full on workspace {row.workspace_id!r}"
        )
        if reason is not None:
            tally.refused.append(reason)
            continue
        try:
            await _resume(row, by, deps)
        except (NotFoundError, ConflictError) as exc:
            logger.info("resume_failed: session %s is left as it is: %s", row.id, exc)
            tally.not_ready.append(str(exc))
        except Exception as exc:  # noqa: BLE001 - the others still get their restart
            logger.exception("resume_failed: session %s could not be restarted", row.id)
            tally.broke.append(str(exc))
        else:
            tally.resumed.append(row.id)
    return tally


async def _resume(row: WorkspaceSession, by: PrincipalRef | None, deps: DispatchDeps) -> None:
    # A restart also reopens a finished session, so one that somebody else restarted meanwhile must not get here.
    now = await deps.storage_provider.get_storage(WorkspaceSession).get(row.id)
    if now is None or not _is_failed(now):
        raise ConflictError(f"session {row.id!r} is no longer a failed session")
    # As the console's Restart: calls the failed run left pending are over.
    await cancel_pending_external(
        call_storage=deps.storage_provider.get_storage(ExternalToolCall), session_id=row.id, reason="session restarted",
    )
    await restart_session(
        workspace_id=row.workspace_id,
        session_id=row.id,
        instruction=None,
        human_intent=False,
        reset_deps=SessionResetDeps(
            storage_provider=deps.storage_provider,
            workspace_registry=deps.workspace_registry,
            event_bus=deps.event_bus,
            claim_engine=deps.claim_engine,
        ),
        wake_deps=SessionWakeDeps(
            storage_provider=deps.storage_provider,
            scheduler=deps.scheduler,
            claim_engine=deps.claim_engine,
            workspace_registry=deps.workspace_registry,
            event_bus=deps.event_bus,
        ),
        by=by,
    )


def _result(sub: Subscription, tally: _Tally) -> SubscriptionDispatchResult:
    left = [*tally.broke, *tally.refused, *tally.not_ready]
    if tally.resumed:
        if left:
            logger.warning(
                "trigger %s subscription %s resumed %d failed sessions and left %d: %s",
                sub.trigger_id, sub.id, len(tally.resumed), len(left), left[0],
            )
        return SubscriptionDispatchResult(ok=True, artefact_id=tally.resumed[0])
    if tally.broke or tally.refused:
        return SubscriptionDispatchResult(
            ok=False, error_code="dispatch_failed" if tally.broke else "resume_refused",
            error_message=f"none of {len(left)} failed sessions was resumed: {left[0]}",
        )
    if tally.not_ready:
        return SubscriptionDispatchResult(ok=True, skipped=True, error_code="skipped_not_resumable", error_message=left[0])
    return SubscriptionDispatchResult(
        ok=True, skipped=True, error_code="skipped_nothing_failed", error_message="no failed session to resume",
    )


register("resume_failed", ResumeFailedDispatcher())


__all__ = ["ResumeFailedDispatcher"]
