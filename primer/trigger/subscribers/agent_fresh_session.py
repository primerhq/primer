"""agent_fresh_session subscription dispatcher — Spec §5.2.

An ``agent_fresh_session`` subscription points at one workspace +
agent pair. On fire, the dispatcher spins up a brand-new
:class:`WorkspaceSession` bound to that agent and seeds it with the
rendered payload as the initial user instruction. The factory
(:mod:`primer.workspace.session_factory`) owns the persist + claim +
auto-start steps so this dispatcher and the REST router share a
single canonical create path.

Parallelism: ``skip`` queries for any non-terminal session attributed
to this subscription via ``metadata.subscription_id`` and returns a
skip if one is in flight; ``queue`` always creates.
"""

from __future__ import annotations

import logging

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
        # A target outside the reach recorded on the subscription (saved from a session outside prime) is refused before anything else: no
        # session is made in a workspace its saver could not reach (review of #870, F1).
        out_of_reach = await refuse_fire_out_of_reach(sub, deps.storage_provider)
        if out_of_reach is not None:
            return SubscriptionDispatchResult(ok=False, error_code=TARGET_OUT_OF_REACH, error_message=out_of_reach)

        # A gone subscription owner (deleted, disabled, revoked or expired token) refuses the fire up front: the run would be
        # theirs and could never run, so no session is made and the failure shows on the subscription (review of #853 B1).
        gone = await unresolvable_subscription_owner(sub, deps.storage_provider)
        if gone is not None:
            return SubscriptionDispatchResult(ok=False, error_code=OWNER_UNRESOLVABLE, error_message=gone)

        if sub.parallelism == "skip":
            skip = await check_subscription_busy(
                sub, deps, fire_context=fire_context,
            )
            if skip is not None:
                return skip

        # Go through start_workspace_session (NOT create_session) so the
        # on-disk session slot is allocated via the workspace backend before
        # the row is auto-started. create_session alone persists the
        # scheduler-visible row but never allocates the
        # .state/sessions/<sid>/ directory, so the worker's
        # workspace.get_session(sid) returns None and the agent turn never
        # runs (the session silently ends with no transcript). This is the
        # same canonical path the REST route + create_workspace_session MCP
        # tool use. Requires a live workspace_registry: fire paths that lack
        # one (and so cannot allocate a slot) surface a loud dispatch_failed
        # below rather than a silent never-runs.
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
        # A report-back target: when the config names one and it exists and has not ended,
        # the fired session reports its end to it (report_back true, the target as its
        # parent). A target gone or ended by fire time degrades gracefully: the session is
        # still created, without the report, with one warning naming the subscription and
        # the target - a fire never fails on its report target.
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
                # Trigger/webhook-fired agent sessions are one-shot: no
                # interactive human is driving them, so they must END on a
                # clean turn. Without this, studio-agents-interact's
                # interactive-by-default (agent ⇒ interactive) downgrades the
                # terminal ENDED to WAITING and the session parks forever,
                # hanging every caller that waits for a terminal state.
                autonomous=True,
                metadata=None,
                # Trigger provenance is system metadata: a caller's metadata may not set these keys (security review GS-1).
                system_metadata={
                    "trigger_id": sub.trigger_id,
                    "subscription_id": sub.id,
                    "fire_id": fire_id,
                    "fired_at": fire_context.get("fired_at"),
                },
                parent_session_id=report_parent,
                report_back=report_back,
                # The run is the owners', ranked by their current roles,
                # never an internal actor (security review A-20); the
                # trigger provenance rides in the metadata above.
                initiated_by=await principal_for_fire(
                    sub, deps.storage_provider,
                ),
                # The configured priority rides the fire as an override of the
                # agent default (spec 7.10); None keeps the fire's own choice.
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
