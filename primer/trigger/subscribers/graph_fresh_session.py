"""graph_fresh_session subscription dispatcher — Spec §5.3.

A ``graph_fresh_session`` subscription points at one workspace + graph
pair. On fire, the rendered payload is parsed as JSON to produce the
graph's ``graph_input``; the dispatcher then spins up a fresh
:class:`WorkspaceSession` bound to that graph through the shared
:func:`primer.workspace.session_factory.create_session` factory.

Parallelism semantics match the agent_fresh variant — ``skip``
declines firing when any non-terminal session attributed to this
subscription already exists; ``queue`` always creates.
"""

from __future__ import annotations

import json
import logging

from primer.model.storage import Op, OffsetPage
from primer.model.trigger import Subscription
from primer.model.workspace_session import (
    GraphSessionBinding,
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


class GraphFreshSessionDispatcher:
    """Dispatcher for ``graph_fresh_session`` subscriptions."""

    kind = "graph_fresh_session"

    async def dispatch(
        self,
        sub: Subscription,
        *,
        rendered_payload: str,
        fire_context: dict,
        fire_id: str,
        deps: DispatchDeps,
    ) -> SubscriptionDispatchResult:
        # A target outside the reach recorded on the subscription is refused before anything else (review of #870, F1).
        out_of_reach = await refuse_fire_out_of_reach(sub, deps.storage_provider)
        if out_of_reach is not None:
            return SubscriptionDispatchResult(ok=False, error_code=TARGET_OUT_OF_REACH, error_message=out_of_reach)

        # The rendered payload IS the graph_input; the workspace graph
        # executor reads ``session.metadata['graph_input']`` so the
        # payload must parse as a JSON object.
        try:
            graph_input = json.loads(rendered_payload)
        except (TypeError, json.JSONDecodeError) as exc:
            return SubscriptionDispatchResult(
                ok=False,
                error_code="graph_input_invalid",
                error_message=str(exc),
            )
        if not isinstance(graph_input, dict):
            return SubscriptionDispatchResult(
                ok=False,
                error_code="graph_input_invalid",
                error_message="graph_input must be a JSON object",
            )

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

        # Use start_workspace_session (NOT create_session) so the on-disk
        # graph-holder slot is allocated via the workspace backend before
        # the row auto-starts. create_session alone never allocates the
        # .state/sessions/<sid>/ directory, so the worker's
        # workspace.get_session(sid) returns None and the graph never runs
        # (the session silently ends with no transcript). This mirrors the
        # canonical REST + create_workspace_session path and requires a live
        # workspace_registry.
        if deps.workspace_registry is None:
            return SubscriptionDispatchResult(
                ok=False,
                error_code="dispatch_failed",
                error_message=(
                    "graph_fresh_session requires a workspace_registry to "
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
                binding=GraphSessionBinding(graph_id=sub.config.graph_id),
                initial_instructions=None,
                graph_input=graph_input,
                auto_start=True,
                metadata=None,
                # Trigger provenance is system metadata: a caller's metadata may not set these keys (security review GS-1).
                system_metadata={
                    "trigger_id": sub.trigger_id,
                    "subscription_id": sub.id,
                    "fire_id": fire_id,
                    "fired_at": fire_context.get("fired_at"),
                    "graph_input": graph_input,
                },
                parent_session_id=report_parent,
                report_back=report_back,
                # The run is the owners', ranked by their current roles,
                # never an internal actor (security review A-20); the
                # trigger provenance rides in the metadata above.
                initiated_by=await principal_for_fire(
                    sub, deps.storage_provider,
                ),
                fire_metadata=deps.require_fire_metadata(sub.trigger_id),
                deps=factory_deps,
            )
        except Exception as exc:  # noqa: BLE001 — defensive perimeter
            return SubscriptionDispatchResult(
                ok=False,
                error_code="dispatch_failed",
                error_message=str(exc),
            )
        return SubscriptionDispatchResult(ok=True, artefact_id=session.id)


register("graph_fresh_session", GraphFreshSessionDispatcher())


__all__ = ["GraphFreshSessionDispatcher"]
