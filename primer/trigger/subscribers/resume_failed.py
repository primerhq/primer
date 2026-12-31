"""resume_failed: restart the sessions that ended ``failed``, without adding a message to them.

The restart is the console's Restart with no text: an agent goes on from its history, a graph runs again from its start.
The turn runs as the person whose input it still has to answer, never as the subscription's owner.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

from primer.authz import may_drive
from primer.model.except_ import ConflictError, NotFoundError
from primer.model.storage import CursorPage
from primer.model.trigger import Subscription
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.session.children import descendants
from primer.session.enqueue import SessionWakeDeps
from primer.session.reset import resume_failed_session
from primer.storage.q import Q
from primer.trigger.owner import OWNER_UNRESOLVABLE, principal_for_fire, refuse_steer_above_fire, unresolvable_subscription_owner
from primer.trigger.reach import TARGET_OUT_OF_REACH, owner_holds_full, refuse_fire_out_of_reach
from primer.trigger.subscribers import DispatchDeps, SubscriptionDispatchResult, register

logger = logging.getLogger(__name__)

_PAGE = 200
# The fire's result is shown to whoever reads the trigger, who may not know the workspaces: it names none, and no error text.
_NOT_READY = "a failed session changed meanwhile, or its workspace is gone"
_NO_ACCESS = "a failed session below the target runs in a workspace the owner of this subscription has no full access to"
# Not ``workspace_lost``: that ends every session of the workspace, the idle and the paused ones too.
_FAILED = "failed"


@dataclass
class _Tally:
    """What became of the failed sessions one fire found: ids that run again, and why each other one does not."""

    resumed: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)    # access or rank
    not_ready: list[str] = field(default_factory=list)  # changed since it was read, or its workspace is gone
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
    """Whether something went wrong. A graph also ends ``failed`` when an approval was not given, and a restart would only ask again."""
    return (
        row.status == SessionStatus.ENDED and row.ended_reason == _FAILED and not (row.ended_detail or "").startswith("tool_approval_")
    )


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
        .where("ended_reason", _FAILED).build()
    )
    found: list[WorkspaceSession] = []
    cursor: str | None = None
    while True:
        page = await storage.find(query, CursorPage(cursor=cursor, length=_PAGE))
        found.extend(row for row in page.items if _is_failed(row))
        cursor = page.next_cursor
        if cursor is None:
            return sorted(found, key=lambda row: row.created_at)  # a parent is older than its children


async def _resume_all(sub: Subscription, failed: list[WorkspaceSession], deps: DispatchDeps) -> _Tally:
    tally = _Tally()
    wake = SessionWakeDeps(
        storage_provider=deps.storage_provider, scheduler=deps.scheduler, claim_engine=deps.claim_engine,
        workspace_registry=deps.workspace_registry, event_bus=deps.event_bus,
    )
    for row in failed:
        # Read again: somebody else may have restarted it, or written to it, since it was found.
        now = await deps.storage_provider.get_storage(WorkspaceSession).get(row.id)
        if now is None or not _is_failed(now):
            tally.not_ready.append(_NOT_READY)
            continue
        reason = await _refusal(sub, now, deps)
        if reason is not None:
            tally.refused.append(reason)
            continue
        try:
            await resume_failed_session(now, deps=wake)
        except (NotFoundError, ConflictError) as exc:
            logger.info("resume_failed: session %s is left as it is: %s", row.id, exc)
            tally.not_ready.append(_NOT_READY)
        except Exception as exc:  # noqa: BLE001 - the others still get their restart
            logger.exception("resume_failed: session %s could not be restarted", row.id)
            tally.broke.append(f"a session could not be restarted ({type(exc).__name__})")
        else:
            tally.resumed.append(row.id)
    return tally


async def _refusal(sub: Subscription, row: WorkspaceSession, deps: DispatchDeps) -> str | None:
    """Why the fire may not restart ``row``, else None: the owner needs full access to its workspace, and neither its creator nor
    the person it still answers may outrank the fire. Asked for each session: a long fire may outlive an access or a role.
    """
    # The sessions below the target may run in other workspaces.
    if not await owner_holds_full(sub, deps.storage_provider, row.workspace_id):
        return _NO_ACCESS
    reason = await refuse_steer_above_fire(sub, row, deps.storage_provider)
    if reason is None and row.turn_person is not None and not may_drive(
        await principal_for_fire(sub, deps.storage_provider), row.turn_person,
    ):
        reason = "the person whose message the session still has to answer outranks this fire"
    return reason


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
