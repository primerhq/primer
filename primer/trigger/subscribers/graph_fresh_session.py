"""graph_fresh_session: on fire, a new graph session with the rendered payload (JSON) as ``graph_input``.

``skip`` declines while a session of this subscription holds the gate; ``queue`` always creates.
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
        # A target the owner cannot reach is refused before anything else.
        out_of_reach = await refuse_fire_out_of_reach(sub, deps.storage_provider)
        if out_of_reach is not None:
            return SubscriptionDispatchResult(ok=False, error_code=TARGET_OUT_OF_REACH, error_message=out_of_reach)

        # The payload is the graph_input (``session.metadata['graph_input']``), so it must parse as a JSON object.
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

        # A gone owner refuses up front: no session, the subscription records it.
        gone = await unresolvable_subscription_owner(sub, deps.storage_provider)
        if gone is not None:
            return SubscriptionDispatchResult(ok=False, error_code=OWNER_UNRESOLVABLE, error_message=gone)

        if sub.parallelism == "skip":
            skip = await check_subscription_busy(
                sub, deps, fire_context=fire_context,
            )
            if skip is not None:
                return skip

        # start_workspace_session, not create_session: only it allocates the on-disk graph-holder slot, without which the graph
        # silently never runs. Needs a live workspace_registry.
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
        try:
            session = await start_workspace_session(
                workspace_id=sub.config.workspace_id,
                binding=GraphSessionBinding(graph_id=sub.config.graph_id),
                initial_instructions=None,
                graph_input=graph_input,
                auto_start=True,
                metadata=None,
                # Trigger provenance is system metadata: a caller's metadata may not set these keys.
                system_metadata={
                    "trigger_id": sub.trigger_id,
                    "subscription_id": sub.id,
                    "fire_id": fire_id,
                    "fired_at": fire_context.get("fired_at"),
                    "graph_input": graph_input,
                },
                parent_session_id=report_parent,
                report_back=report_back,
                # The run is the owners', ranked by their current roles, never an internal actor.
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
