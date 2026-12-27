"""agent_fresh_session: on fire, a new session on the agent with the rendered payload as its instruction.

``skip`` declines while a session of this subscription holds the gate; ``queue`` always creates.
"""

from __future__ import annotations

import logging

from primer.model.envelope import RELAY_EVERY_TURN_KEY
from primer.model.storage import Op, OffsetPage
from primer.model.trigger import Subscription
from primer.model.workspace_session import (
    AgentSessionBinding,
    SessionStatus,
    WorkspaceSession,
)
from primer.storage.q import Q
from primer.trigger.subscribers import (
    DispatchDeps,
    SubscriptionDispatchResult,
    check_subscription_busy,
    register,
)
from primer.trigger.owner import OWNER_UNRESOLVABLE, principal_for_fire, unresolvable_subscription_owner
from primer.trigger.reach import TARGET_OUT_OF_REACH, refuse_fire_out_of_reach
from primer.workspace.session_factory import (
    SessionFactoryDeps,
    start_workspace_session,
)


logger = logging.getLogger(__name__)


class AgentFreshSessionDispatcher:
    """Dispatcher for ``agent_fresh_session`` subscriptions."""

    kind = "agent_fresh_session"

    async def dispatch(
        self,
        sub: Subscription,
        *,
        rendered_payload: str,
        fire_context: dict,
        fire_id: str,
        deps: DispatchDeps,
    ) -> SubscriptionDispatchResult:
        # A target the owner cannot reach is refused before anything else.
        out_of_reach = await refuse_fire_out_of_reach(sub, deps.storage_provider)
        if out_of_reach is not None:
            return SubscriptionDispatchResult(ok=False, error_code=TARGET_OUT_OF_REACH, error_message=out_of_reach)

        # A gone owner (deleted, disabled, revoked or expired token) refuses up front: no session, the subscription records it.
        gone = await unresolvable_subscription_owner(sub, deps.storage_provider)
        if gone is not None:
            return SubscriptionDispatchResult(ok=False, error_code=OWNER_UNRESOLVABLE, error_message=gone)

        if sub.parallelism == "skip":
            skip = await check_subscription_busy(
                sub, deps, fire_context=fire_context,
            )
            if skip is not None:
                return skip

        # start_workspace_session, not create_session: only it allocates the on-disk session slot, without which the worker finds no
        # session and the turn silently never runs. Needs a live workspace_registry.
        if deps.workspace_registry is None:
            return SubscriptionDispatchResult(
                ok=False,
                error_code="dispatch_failed",
                error_message=(
                    "agent_fresh_session requires a workspace_registry to "
                    "allocate the on-disk session slot; the fire path did "
                    "not thread one"
                ),
            )
        factory_deps = SessionFactoryDeps(
            storage_provider=deps.storage_provider,
            claim_engine=deps.claim_engine,
            scheduler=deps.scheduler,
            workspace_registry=deps.workspace_registry,
        )
        # Report-back target: if it is gone or ended by fire time the session is still created without the report, with one warning.
        report_back = False
        report_parent = None
        if sub.config.report_to_session_id:
            target_row = await deps.storage_provider.get_storage(WorkspaceSession).get(
                sub.config.report_to_session_id,
            )
            if target_row is not None and target_row.status is not SessionStatus.ENDED:
                report_back = True
                report_parent = sub.config.report_to_session_id
            else:
                logger.warning(
                    "trigger subscription %s: report target %s is gone or ended; the fired "
                    "session starts without report-back", sub.id, sub.config.report_to_session_id,
                )
        # A chat's conversation is marked with the row, not only by the router after the fire: the first turn can be
        # claimed in between, and the mark is what says a person reads the answer.
        in_chat = (
            deps.binds_conversation is not None
            and deps.binds_conversation(sub)
            and deps.require_fire_metadata(sub.trigger_id).interactive
        )
        try:
            session = await start_workspace_session(
                workspace_id=sub.config.workspace_id,
                binding=AgentSessionBinding(agent_id=sub.config.agent_id),
                initial_instructions=rendered_payload,
                # The configured runbook is resolved here (404 when the page was
                # removed after save) so the failure names the page.
                base_runbook=sub.config.base_runbook,
                graph_input=None,
                auto_start=True,
                # Fired sessions are one-shot: without this the interactive default turns a clean ENDED into WAITING and callers hang.
                autonomous=True,
                metadata=None,
                # Trigger provenance is system metadata: a caller's metadata may not set these keys.
                system_metadata={
                    "trigger_id": sub.trigger_id,
                    "subscription_id": sub.id,
                    "fire_id": fire_id,
                    "fired_at": fire_context.get("fired_at"),
                    **({RELAY_EVERY_TURN_KEY: True} if in_chat else {}),
                },
                parent_session_id=report_parent,
                report_back=report_back,
                # The run is the owners', ranked by their current roles, never an internal actor.
                initiated_by=await principal_for_fire(
                    sub, deps.storage_provider,
                ),
                # The configured priority overrides the agent default; None keeps the fire's choice.
                fire_priority=sub.config.priority,
                fire_metadata=deps.require_fire_metadata(sub.trigger_id),
                deps=factory_deps,
            )
        except Exception as exc:  # noqa: BLE001 — defensive perimeter
            logger.exception(
                "agent_fresh_session: start_workspace_session failed for "
                "sub %s", sub.id,
            )
            return SubscriptionDispatchResult(
                ok=False,
                error_code="dispatch_failed",
                error_message=str(exc),
            )
        return SubscriptionDispatchResult(ok=True, artefact_id=session.id)


register("agent_fresh_session", AgentFreshSessionDispatcher())


__all__ = ["AgentFreshSessionDispatcher"]
