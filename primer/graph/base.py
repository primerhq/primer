"""The shared base for graph executors: a Pregel-style superstep loop (ready set, concurrent nodes, edge evaluation,
iteration bump). Live streaming, subgraph execution and persistence at superstep boundaries go through subclass hooks
(_load_node_history, _persist_node_turn, _save_state, _build_sub_executor); state is serialised mid-flight by
snapshot_state.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from primer.common.log import redact_credentials
from primer.agent.call_scope import CallScope, bind_call_scope, current_call_scope, current_interrupt
from primer.agent.loop import _PARK_STOPPED_REFUSAL, run_agent_turn
from primer.agent.parked_round import ParkedRound
from primer.agent.stoppable_call import run_under_stop
from primer.agent.tool_manager import ToolExecutionManager
from primer.coordinator.outage import ends_the_turn
from primer.graph.router import RouterRegistry
from primer.graph.template import InputTemplateError
from primer.model.chat import (
    ExtendedEvent,
    Message,
    StreamEvent,
    ToolResultPart,
    ToolTurnCapReached,
    TurnWallClockReached,
    TurnStreamFailure,
    _GraphNodeEvent,
)
from primer.model.except_ import ConfigError
from primer.model.graph import (
    FanOutSpec,
    Graph,
    GraphContext,
    NodeOutput,
    NodeRuntimeState,
    NodeRuntimeStatus,
    _CallableRouter,
    _ConditionalEdge,
    _EndNode,
    _GraphNodeRef,
    _JsonPathRouter,
    _StaticEdge,
    _ToolCallNode,
    build_execution_context,
)
from primer.model.problem_details import ProblemDetails
from primer.model.turn_log import (
    TurnLogCompleted,
    TurnLogFailed,
    TurnLogStarted,
    TurnLogSuperstepEnded,
    TurnLogSuperstepStarted,
)
from primer.model.workspace_session import SessionStatus
from primer.model.yield_ import ToolWaitPark, YieldToWorker, gate_id_of, wait_deadline
from primer.observability.turn_log_writer import (
    NoopTurnLogWriter,
    TurnLogWriter,
    safe_append as _safe_graph_turn_log,
    to_problem_details,
)


if TYPE_CHECKING:
    from primer.int.object_store import ObjectStore
    from primer.int.llm import LLM
    from primer.model.agent import Agent
    from primer.model.chat import ToolResultPart
    from primer.model_profile import ResolvedModel
    from primer.model.yield_ import YieldCancelled, YieldTimeout
    from primer.session.persistence import _CoalesceState


logger = logging.getLogger(__name__)


# Re-exported from _node_refs so tests and callers importing these names keep working unchanged.
from primer.graph._node_refs import (  # noqa: E402
    _EndOutputResult,
    _FanInOutputResult,
    _FanoutDrainState,
    _FanoutInstance,
    _FanoutSourceInvalid,
    _GraphEndOutputEvent,
    _GraphErrorEvent,
    _GraphTransitionEvent,
    _NodeDone,
    _PendingAgentYield,
    _PendingToolCall,
    _PendingToolWait,
    _RoutingFailed,
    _ToolApprovalRejected,
    _ToolCallOutputResult,
    _ToolDispatchBarrier,
    _GraphStopped,
    _approved_inner_call,
    _is_value_yield_toolcall,
    _map_toolcall_result,
    _resume_value_yield_toolcall,
    _materialise_begin_output,
    _render_end_output,
    _render_fanin_output,
    _resolve_fanout_spec,
    _resolve_initial_ready_node,
    _resolve_toolcall_arguments,
    await_tool_dispatch_barrier,
)
from primer.graph._checkpoint import (  # noqa: E402
    _CheckpointMixin,
    _pending_agent_yield_matches_record,
)
from primer.graph._agent_node import _AgentNodeMixin  # noqa: E402
from primer.graph._node_identity import (  # noqa: E402
    enter_node_run,
    reset_current_graph_node_id,
    reset_current_toolcall,
    set_current_graph_node_id,
    set_current_toolcall,
)
from primer.graph._routing import _RoutingMixin  # noqa: E402
# ``_SubgraphFailed`` is raised by ``_NodeDispatchMixin._stream_subgraph_node``;
# it lives alongside that mixin and is re-exported here so existing references
# to ``primer.graph.base._SubgraphFailed`` keep resolving unchanged.
from primer.graph._node_dispatch import (  # noqa: E402
    _NodeDispatchMixin,
    _SubgraphFailed,
)

# Default per-superstep admission bound on concurrently-running nodes. A wide
# fan-out (map/broadcast) still runs every ready node, just at most this many
# at once — each node is an LLM loop + workspace persistence, so an unbounded
# fan-out would otherwise spawn unbounded concurrent agent tasks. Deployments
# override this via ``WorkerConfig.max_parallel_nodes`` (threaded through the
# worker executor builders); direct/test callers can pass the constructor kwarg.
DEFAULT_MAX_PARALLEL_NODES: int = 16


class _BaseGraphExecutor(
    _CheckpointMixin,
    _AgentNodeMixin,
    _RoutingMixin,
    _NodeDispatchMixin,
    ABC,
):
    """Pregel-style graph runtime base class with live event streaming."""

    def __init__(
        self,
        *,
        graph: Graph,
        agent_resolver: Callable[[str], Awaitable["Agent"]],
        llm_resolver: Callable[..., Awaitable[tuple["LLM", "ResolvedModel"]]],
        # Called as (agent) normally and (agent, profile_id) only when a
        # node overrides the agent default, so single-argument resolvers
        # stay valid.
        tool_manager_resolver: Callable[
            ["Agent"], Awaitable[ToolExecutionManager]
        ] | None = None,
        graph_resolver: Callable[[str], Awaitable[Graph]] | None = None,
        router_registry: RouterRegistry | None = None,
        principal: str | None = None,
        max_parallel_nodes: int = DEFAULT_MAX_PARALLEL_NODES,
        object_store: "ObjectStore | None" = None,
        turn_no: int | None = None,
        tool_calls_as_claims_enabled: bool = False,
    ) -> None:
        self._graph = graph
        self._agent_resolver = agent_resolver
        # Per-superstep concurrency cap for node-task execution (BE5). Clamp
        # to >=1 so a misconfigured 0/negative can never deadlock the loop.
        self._max_parallel_nodes = max(1, int(max_parallel_nodes))
        self._llm_resolver = llm_resolver
        self._tool_manager_resolver = tool_manager_resolver
        self._graph_resolver = graph_resolver
        self._router_registry = router_registry or RouterRegistry()
        self._principal = principal
        # Forwarded to run_agent_turn by _AgentNodeMixin so artifact-backed
        # parts resolve to inline bytes before the LLM sees them. None is a
        # no-op -- see hydrate_prompt_parts.
        self._object_store = object_store
        # The enclosing session turn's own turn number, forwarded to run_agent_turn by _AgentNodeMixin so the
        # tool-dispatch seam can scope any ToolCallTask rows it creates. None is a no-op for callers that haven't opted
        # into tool_calls_as_claims.
        self._turn_no = turn_no
        # Top level only: a subgraph node's child graph and a nested subagent turn never inherit this, and
        # their calls run inside the turn (see WorkspaceGraphExecutor._build_sub_executor).
        self._tool_calls_as_claims_enabled = tool_calls_as_claims_enabled
        # The per-turn _CoalesceState _agent_node.py's mixin needs to build a NODE-QUALIFIED resolve_scoped_call closure
        # fresh at each dispatch: unlike the chat/workspace surface's single turn-wide resolver, keyed (None, raw_id),
        # the graph surface's coalesce_state.scoped_call_ids is keyed (node_id, raw_id) - concurrent fan-out siblings
        # reuse raw provider ids. Bound post-construction via bind_coalesce_state. None is a no-op for callers that
        # haven't opted in.
        self._coalesce_state: "_CoalesceState | None" = None
        # A CHILD executor's way to wait on its parent's drainer: set by the parent's _stream_subgraph_node (bind_parent_dispatch_barrier), None for a top-level executor.
        self._parent_dispatch_barrier: "Callable[[], Awaitable[None]] | None" = None
        # Ambient run context exposed to node templates as ``ctx``. The base
        # executor is surface-agnostic, so default to an in-memory context;
        # WorkspaceGraphExecutor overrides this with real workspace ids.
        self._execution_context = build_execution_context()
        # Lookup helpers built once at construction.
        self._nodes_by_id = {n.id: n for n in graph.nodes}
        self._edges_by_from: dict[str, list] = {}
        self._edges_by_to: dict[str, list] = {}
        # Source node ids that own a callable-router out-edge. A callable router's target is unknown statically (it can
        # return any node id at run time), so it is NOT recorded in ``_edges_by_to``. Instead the FanIn ready-set treats
        # any such source as a *potential* upstream while it is still live: see ``_fanin_ready``. Without this a FanIn
        # fed by a callable router could fire before that branch completed.
        self._callable_router_sources: set[str] = set()
        for e in graph.edges:
            self._edges_by_from.setdefault(e.from_node, []).append(e)
            # Only static + json-path conditional edges have statically-known
            # ``to_node``s; callable-router targets are tracked separately
            # (see ``_callable_router_sources`` above).
            if isinstance(e, _StaticEdge):
                self._edges_by_to.setdefault(e.to_node, []).append(e)
            elif isinstance(e, _ConditionalEdge):
                if isinstance(e.router, _JsonPathRouter):
                    for branch in e.router.branches:
                        self._edges_by_to.setdefault(branch.to_node, []).append(e)
                    if e.router.default_to is not None:
                        self._edges_by_to.setdefault(
                            e.router.default_to, []
                        ).append(e)
                elif isinstance(e.router, _CallableRouter):
                    self._callable_router_sources.add(e.from_node)
        # FanOut bookkeeping: ``_pending_fanout`` -- staged instances awaiting drain after the FanOut's own completion
        # within the current superstep. ``_fanout_instances`` -- map of synthesized_id -> _FanoutInstance for the
        # executor's per-instance dispatch path. ``_fanout_target_expected_count`` -- per fan-out target id, the
        # expected number of synthesized instances (for FanIn ready-set).
        self._pending_fanout: dict[str, list[_FanoutInstance]] = {}
        self._fanout_instances: dict[str, _FanoutInstance] = {}
        self._fanout_target_expected_count: dict[str, int] = {}
        # FanOutSpec on_failure policy bookkeeping: ``_instance_to_spec`` -- per synthesized_id, the spawning FanOut id
        # + the FanOutSpec that produced it. ``_fanout_drain_state`` -- per ``f"{fanout_node_id}__{target_id}"`` key
        # (one FanOut may have multiple specs to different targets), tracks completed_count / any_failed / first_failure
        # so the outer loop can decide at end-of-superstep whether to terminate ``failed`` (drain_then_fail) or continue
        # (collect).
        self._instance_to_spec: dict[str, tuple[str, FanOutSpec]] = {}
        self._fanout_drain_state: dict[str, _FanoutDrainState] = {}
        # Mid-graph pause/resume bookkeeping. ``_pending_toolcalls`` accumulates ToolCall nodes that raised
        # :class:`YieldToWorker` during a superstep; the executor saves a checkpoint, re-raises ``YieldToWorker`` upward
        # (the worker parks the session), and ``resume_from_checkpoint`` drains the list on the resume path with
        # ``bypass_approval=True``.
        self._pending_toolcalls: list[_PendingToolCall] = []
        # ``_pending_agent_yields`` accumulates agent nodes that raised
        # :class:`YieldToWorker` (ask_user / approval gate) during a
        # superstep; same park/checkpoint/resume flow as ToolCalls, but
        # resumed by rebuilding the node's agent turn (see
        # ``_resume_agent_node``).
        self._pending_agent_yields: list[_PendingAgentYield] = []
        # ``_pending_tool_waits`` accumulates agent nodes that raised :class:`~primer.model.yield_.ToolWaitPark` during
        # a superstep. A superstep can suspend on ANY MIX of all three; see ``_build_pending_park_yield``/the
        # tool_wait-only park path in ``_checkpoint.py`` for how the mix decides which outer exception the executor
        # raises.
        self._pending_tool_waits: list[_PendingToolWait] = []
        # ``_context`` and ``_ready_set`` are populated by :meth:`invoke`
        # at the top of each superstep and kept on the executor so
        # :meth:`snapshot_state` can serialise them mid-flight. ``None``
        # before the first superstep / after termination.
        self._context: GraphContext | None = None
        # The single source of truth for "nodes that still need a superstep dispatch or have an in-flight (possibly
        # parked) turn that hasn't reached a terminal outcome yet" - maintained incrementally (add on admission, discard
        # on settle - success or failure, never a park) rather than by set arithmetic at read time.
        self._ready_set: set[str] = set()
        # Sticky terminal-reason fields, set once (first un-suppressed failure wins) the moment ``any_failed`` fires in
        # _run_superstep_loop's classification loop, and round-tripped through snapshot_state/restore_state exactly like
        # _ready_set - so a failure discovered in the same superstep as an unrelated park is not silently discarded when
        # that park raises (any_failed itself is a pure per-call local of _run_superstep_loop and does NOT survive the
        # exception unwind on its own).
        self._pending_ended_reason: str | None = None
        self._pending_ended_detail: str | None = None
        # Why the run ended ``failed`` when it did so with NO ``_GraphErrorEvent`` and NO failed node: an edge that
        # could not be evaluated (a router that is not registered, one that names a node that does not exist). ``None``
        # otherwise. Read by ``primer.graph.invoke_graph`` to tell the invoking agent what failed.
        self._last_failure_text: str | None = None
        # Node ids that have entered the ready set at least once this run. Used by ``_fanin_ready`` to decide whether a
        # callable-router source is a *live* potential upstream (admitted but not yet resolved) that a FanIn must wait
        # for, vs. a branch that never activated (which must NOT block the FanIn). Not part of the serialised
        # checkpoint.
        self._admitted: set[str] = set()
        # One-shot guard: once a ``max_iterations`` hit has been rerouted via
        # ``graph.on_max_iterations``, the cap no longer trips (so the finalize
        # tail can run to completion without re-triggering).
        self._max_iter_routed: bool = False
        self._node_states: dict[str, NodeRuntimeState] = {}
        # 6.2: True only around _save_cancelled's own _save_state. The workspace executor then commits the run as of its
        # LAST commit (the head of the cut superstep, or the boundary before it), marked ENDED/cancelled, without this
        # superstep's buffered node turns: a resume re-runs the cut superstep whole, so nothing it did may be committed.
        self._saving_cut: bool = False
        # The identity of THIS run, which the persisted state.json is keyed by: a reclaim of the same run resumes it,
        # any other run with the same state subtree starts fresh. The worker binds the session row's (invocation,
        # turn_no); a child takes the executing parent node's key (bind_run_id).
        self._run_id: str = f"turn-{turn_no}"

        # Turn-log emission. Subclasses (WorkspaceGraphExecutor /
        # GraphExecutor) override the factory and graph-level writer in
        # their __init__ to wire real backends; the base defaults emit
        # no-ops so legacy callers and graph unit tests run without
        # side effect.
        self._turn_log_factory: Callable[[str], TurnLogWriter] = (
            lambda node_id: NoopTurnLogWriter()
        )
        self._graph_turn_log: TurnLogWriter = NoopTurnLogWriter()
        # Per-node writers are cached for the lifetime of the executor
        # so a node that runs across multiple supersteps keeps writing
        # to the same monotonic seq stream. Without this cache, every
        # superstep restarts seq=1 -- breaks since_seq pagination and
        # collides StorageTurnLogWriter.id which embeds the seq.
        self._node_turn_logs: dict[str, TurnLogWriter] = {}
        # Set by `_run_superstep_loop` at each iteration boundary so
        # `_stream_node` can stamp the active superstep on its events.
        self._current_superstep_id: str | None = None

    #: The Stop of the turn that owns this run (:meth:`bind_interrupt_event`), and whether it ended the run. A child
    #: run and a resumed one bind none: they read the Stop of the call they run in, and raise to it.
    _interrupt_event: "asyncio.Event | None" = None
    was_interrupted: bool = False

    def bind_interrupt_event(self, event: "asyncio.Event | None") -> None:
        """Bind the turn's Stop: once set, the run ends where it is, saved cancelled, and sets ``was_interrupted``.
        Its nodes, and everything they call, read it as ``current_interrupt()``.
        """
        self._interrupt_event = event

    def _raise_if_stopped(self) -> None:
        stop = self._interrupt_event or current_interrupt()
        if stop is not None and stop.is_set():
            raise _GraphStopped

    async def save_stopped(self) -> None:
        """A run a Stop cut is saved as one closed mid-flight is (:meth:`_save_cancelled`)."""
        await self._save_cancelled(self._context, self._node_states)
        self.was_interrupted = True

    def bind_coalesce_state(self, coalesce_state: "_CoalesceState | None") -> None:
        """Bind the per-turn ``_CoalesceState``.

        Post-construction setter: ``primer.session.dispatch`` builds this executor BEFORE its own ``coalesce_state``
        exists, so it cannot be constructor-injected. Re-bound EVERY turn -- never cached across turns.
        """
        self._coalesce_state = coalesce_state

    def bind_parent_dispatch_barrier(
        self, barrier: "Callable[[], Awaitable[None]] | None",
    ) -> None:
        """Chain this (child) executor's dispatch barrier to its parent's.

        Set by :meth:`_stream_subgraph_node`. A child's drainer resolves a node's :class:`_ToolDispatchBarrier` once the
        child's events reached the PARENT's queue, which is not yet "written by session dispatch": it first awaits this,
        a barrier on the parent's queue, then resolves its own. ``None`` (the default) resolves at once.
        """
        self._parent_dispatch_barrier = barrier

    @property
    def graph(self) -> Graph:
        return self._graph

    def _would_run_an_inner_call(self, entry: "_PendingToolCall") -> bool:
        """Whether resuming ``entry`` would run a gated INNER call (:func:`_approved_inner_call`) rather than the node's own tool: the entries one decision must not run together."""
        try:
            node_def = self._resolve_node_def(entry.node_id)
        except KeyError:
            return False               # topology drifted: the resume loop fails this node, it runs nothing
        return isinstance(node_def, _ToolCallNode) and _approved_inner_call(entry, node_def) is not None

    async def resume_from_checkpoint(
        self,
        checkpoint: dict[str, Any],
        *,
        resumed_tcid: str | None = None,
        agent_tool_result: "Message | None" = None,
        toolcall_payload: "dict[str, Any] | YieldTimeout | YieldCancelled | None" = None,
        resolved_tool_wait: "dict[str, list[ToolResultPart]] | None" = None,
        resume_session_id: str | None = None,
        resolve_provider: "Callable[[str], Awaitable[Any]] | None" = None,
        resumed_event_key: str | None = None,
        resumed_gate_id: str | None = None,
        resumed_agent_entry: dict[str, Any] | None = None,
        wake_only: bool = False,
        approved: bool = True,
    ) -> AsyncIterator[StreamEvent]:
        """Restore from a checkpoint and continue the graph: the entries the reply selects are resumed, the others
        re-park.

        ``resumed_event_key`` decides before ``resumed_tcid`` (fan-out siblings can share a raw id); with neither, every
        entry is drained. ``resumed_agent_entry`` narrows that to one record, and ``wake_only`` (nobody decided
        anything) selects no ToolCall or agent entry. ``resolved_tool_wait`` holds the results of each tool_wait node
        whose batch is complete.
        """
        self.restore_state(checkpoint)

        context = self._context
        if context is None:
            # Defence in depth: an empty / new checkpoint has no context;
            # treat as a no-op completion.
            return
        node_states = self._node_states

        # Select which pending entries to resume this cycle. Legacy
        # (resumed_tcid None): every pending ToolCall. Per-entry: only the
        # matching tcid; the rest stay pending for the re-park below.
        tc_all = list(self._pending_toolcalls)
        ay_all = list(self._pending_agent_yields)
        tw_all = list(self._pending_tool_waits)
        if wake_only:
            tc_pending = []
            ay_pending = []
        elif resumed_tcid is None and resumed_event_key is None:
            tc_pending = tc_all
            ay_pending = ay_all
        elif resumed_event_key is not None and (
            any(e.parked_event_key == resumed_event_key for e in tc_all)
            or any(e.event_key == resumed_event_key for e in ay_all)
        ):
            tc_pending = [e for e in tc_all if e.parked_event_key == resumed_event_key]
            ay_pending = [e for e in ay_all if e.event_key == resumed_event_key]
        elif resumed_event_key is None:
            # A raw id and no key cannot say which sibling it answers (two fan-out siblings can share the id): resume the FIRST entry that carries it,
            # the one the park projects as its primary (tool calls before agent yields), and leave the others pending. It resumed every one, so a
            # caller that knew only the id (a GraphFrame reply, before the leaf's key was threaded down) drained the siblings with one answer.
            tc_match = [e for e in tc_all if e.tool_call_id == resumed_tcid]
            ay_match = [e for e in ay_all if e.tool_call_id == resumed_tcid]
            if len(tc_match) + len(ay_match) > 1:
                picked = (tc_match + ay_match)[0]
                logger.warning(
                    "resume_from_checkpoint: session %s: %d pending entries share tool_call_id %r and no event key says which was answered; resuming the "
                    "first, node %r",
                    resume_session_id, len(tc_match) + len(ay_match), resumed_tcid, getattr(picked, "node_id", None),
                )
            tc_pending = tc_match[:1]
            ay_pending = [] if tc_match else ay_match[:1]
        else:
            # A key that names no entry (a park written before keys were node-scoped): the raw id decides, as it always did.
            tc_pending = [e for e in tc_all if e.tool_call_id == resumed_tcid]
            ay_pending = [e for e in ay_all if e.tool_call_id == resumed_tcid]
        if resumed_agent_entry is not None:
            tc_pending = []
            ay_pending = [
                entry
                for entry in ay_pending
                if _pending_agent_yield_matches_record(
                    entry, resumed_agent_entry
                )
            ]
        # The agent node's OWN approval gates that no answer was delivered for are answered below by the node's own manager, which RUNS the gated call on an approval (``_resume_agent_node``):
        # they are entries that run a gated call just as a ToolCall entry that runs an inner call is, and one decision judges them together.
        answering = [e for e in ay_pending if agent_tool_result is None and e.is_own_approval_gate]
        # A wake that names a gate runs only that gate's entry: one whose gate id is missing or unreadable stays
        # pending. An approval that names none runs nothing when it selects several. A timeout, rejection or cancel that
        # names none (``approved=False``) rejects every selected entry: the deadline sweeper publishes such timeouts,
        # and a gate left pending would get a fresh deadline for ever.
        if resumed_gate_id is not None:
            tc_pending = [e for e in tc_pending if gate_id_of(e.resume_metadata) == resumed_gate_id]
            ay_pending = [e for e in ay_pending if e not in answering or gate_id_of(e.resume_metadata) == resumed_gate_id]
        elif approved:
            running_an_inner_call = [e for e in tc_pending if self._would_run_an_inner_call(e)]
            if len(running_an_inner_call) + len(answering) > 1:
                logger.warning(
                    "resume_from_checkpoint: session %s: the wake names no gate and %d selected entries would each run a gated call (nodes %s); a decision cannot be shown to be "
                    "any one of them, so none runs and all stay pending",
                    resume_session_id, len(running_an_inner_call) + len(answering), [e.node_id for e in (*running_an_inner_call, *answering)],
                )
                tc_pending = [e for e in tc_pending if e not in running_an_inner_call]
                ay_pending = [e for e in ay_pending if e not in answering]
        # tool_wait selection is readiness-based (resolved_tool_wait), not resumed_tcid-based - a batch has no single
        # "replying tcid", it has N sibling task ids. A node absent from it stays pending: its batch still runs.
        tw_pending = [
            e for e in tw_all if e.node_id in (resolved_tool_wait or {})
        ]
        # Remove the resumed entries; keep the rest on the executor so the
        # re-park snapshot still carries them.
        self._pending_toolcalls = [e for e in tc_all if e not in tc_pending]
        self._pending_agent_yields = [e for e in ay_all if e not in ay_pending]
        self._pending_tool_waits = [e for e in tw_all if e not in tw_pending]
        completed_ids: list[str] = []
        for entry in tc_pending:
            try:
                node_def = self._resolve_node_def(entry.node_id)
            except KeyError:
                node_def = None             # The edited graph no longer has the node; the same drift exit
            if not isinstance(node_def, _ToolCallNode):
                # Topology drifted between checkpoint + resume: the graph was edited while it was parked and this
                # pending ToolCall entry now resolves to another kind of node, which cannot be resumed. The run FAILS,
                # like the other failure exits of this method: marking only the node FAILED would let the main loop end
                # the run "completed". A terminal error event (a resumed child graph is judged by the error event it
                # yields), the node's balanced exit, and ENDED/failed with the detail.
                drift = f"resume: pending ToolCall node id {entry.node_id!r} " + (
                    "no longer exists in the graph" if node_def is None
                    else f"resolves to {type(node_def).__name__!r}, not _ToolCallNode"
                )
                node_states[entry.node_id] = NodeRuntimeState(
                    status=NodeRuntimeStatus.FAILED,
                    last_run_iteration=context.iteration,
                    last_run_at=datetime.now(timezone.utc),
                    error=drift,
                )
                # This node just settled (FAILED) - remove it from the live ready-set invariant now, at the write site,
                # rather than tracking it in a second exclusion set to subtract later. See _ready_set's own docstring.
                self._ready_set.discard(entry.node_id)
                yield _GraphErrorEvent(  # type: ignore[misc]
                    code="topology_drift", message=drift, node_id=entry.node_id,
                )
                yield _GraphTransitionEvent(  # type: ignore[misc]
                    node_id=entry.node_id,
                    node_kind=self._node_kind_for(entry.node_id),
                    phase="exit",
                    status="failed",
                )
                await self._end_failed(iteration=context.iteration, node_states=node_states, ended_detail="topology_drift", node_id=entry.node_id)
                return
            if _is_value_yield_toolcall(entry):
                # Value-yielding tool_call node (e.g. ``system__ask_user``):
                # the node's RESULT is the operator's reply, not a re-run of
                # the tool. Run the tool's resume hook on the operator payload
                # and feed the hook output back as the tool result -- mirrors
                # how an agent-node ask_user yield is resumed via its hook.
                try:
                    result = await _resume_value_yield_toolcall(
                        tool_name=entry.tool_name or "",
                        resume_metadata=entry.resume_metadata or {},
                        tool_call_id=entry.tool_call_id,
                        payload=toolcall_payload,
                        session_id=resume_session_id,
                        resolve_provider=resolve_provider,
                    )
                except Exception as exc:  # noqa: BLE001 -- map to node failure
                    # The call row the node wrote before it parked is answered too (an error answer).
                    if entry.row_call_id is not None:
                        yield self._toolcall_answer_event(
                            entry.node_id, context, entry.row_call_id,
                            ToolResultPart(id=entry.row_call_id, output=str(exc), error=True),
                        )
                    if self._settle_suppressed_failure(entry.node_id, str(exc), "tool_execution_failed", context, node_states):
                        completed_ids.append(entry.node_id)
                        continue
                    fail_out = NodeOutput(
                        text="", parsed=None, history=[],
                        iteration=context.iteration, error=str(exc),
                        ended_detail="tool_execution_failed",
                    )
                    context.nodes[entry.node_id] = fail_out
                    node_states[entry.node_id] = NodeRuntimeState(
                        status=NodeRuntimeStatus.FAILED,
                        last_run_iteration=context.iteration,
                        last_run_at=datetime.now(timezone.utc),
                        error=str(exc),
                    )
                    yield _GraphErrorEvent(  # type: ignore[misc]
                        code="tool_execution_failed", message=str(exc),
                        node_id=entry.node_id,
                    )
                    # Balanced exit for this resumed node (parked → resumed →
                    # failed). The superstep loop deferred this node's exit on
                    # park; emit it here with status="failed".
                    yield _GraphTransitionEvent(  # type: ignore[misc]
                        node_id=entry.node_id,
                        node_kind=self._node_kind_for(entry.node_id),
                        phase="exit",
                        status="failed",
                    )
                    await self._end_failed(iteration=context.iteration, node_states=node_states, ended_detail="tool_execution_failed", node_id=entry.node_id)
                    return
                if entry.row_call_id is not None:
                    yield self._toolcall_answer_event(entry.node_id, context, entry.row_call_id, result)
                mapped = await _map_toolcall_result(
                    result, output_schema=node_def.output_schema
                )
                if mapped.error_code is not None:
                    if self._settle_suppressed_failure(entry.node_id, mapped.error_message or mapped.error_code, mapped.error_code, context, node_states):
                        completed_ids.append(entry.node_id)
                        continue
                    fail_out = NodeOutput(
                        text=mapped.text, parsed=None, history=[],
                        iteration=context.iteration,
                        error=mapped.error_message or mapped.error_code,
                        ended_detail=mapped.error_code,
                    )
                    context.nodes[entry.node_id] = fail_out
                    node_states[entry.node_id] = NodeRuntimeState(
                        status=NodeRuntimeStatus.FAILED,
                        last_run_iteration=context.iteration,
                        last_run_at=datetime.now(timezone.utc),
                        error=mapped.error_message or mapped.error_code,
                    )
                    yield _GraphErrorEvent(  # type: ignore[misc]
                        code=mapped.error_code,
                        message=mapped.error_message or mapped.error_code,
                        node_id=entry.node_id,
                    )
                    # Balanced exit for this resumed node (parked → resumed →
                    # failed). The superstep loop deferred this node's exit on
                    # park; emit it here with status="failed".
                    yield _GraphTransitionEvent(  # type: ignore[misc]
                        node_id=entry.node_id,
                        node_kind=self._node_kind_for(entry.node_id),
                        phase="exit",
                        status="failed",
                    )
                    await self._end_failed(iteration=context.iteration, node_states=node_states, ended_detail=mapped.error_code, node_id=entry.node_id)
                    return
                self._apply_node_result(entry.node_id, _NodeDone(node_id=entry.node_id, output=NodeOutput(
                    text=mapped.text, parsed=mapped.parsed, history=[],
                    iteration=context.iteration,
                ), error=None), context, node_states)
                completed_ids.append(entry.node_id)
                continue
            # The approved dispatch runs under a FRESH call id, not the parked one (the id of the call row is carried in
            # ``entry.row_call_id``): a gate raised inside it builds its event key from the id it is called with, and a
            # reply that names an id selects the gate by it, so a second gate under the first gate's id would answer to
            # the first gate's reply.
            call_token = set_current_toolcall(entry.node_id, str(uuid.uuid4()))
            # A park raised from INSIDE the node's dispatch (a tool that runs a gated tool through the manager,
            # call_tool's gate on its inner tool) gates the INNER call, and approving it runs that call, as the agent
            # path does (``resume_metadata.original_call``); re-dispatching the node's own tool would meet the inner
            # gate again under a new id, for ever. The inner call goes through the same hook, so a rejection (which
            # replaces the hook) cannot run it.
            try:
                inner_call = _approved_inner_call(entry, node_def)       # inside the try: a park that cannot be read must not leave the call id published for the rest of the task
                result = await run_under_stop(
                    lambda: self._dispatch_toolcall_with_bypass(
                        node_def, entry.arguments,
                        **({"inner_call": inner_call} if inner_call is not None else {}),
                    ),
                    name="graph tool_call node",
                )
                if result is None:
                    if entry.row_call_id is not None:
                        yield self._toolcall_answer_event(
                            entry.node_id, context, entry.row_call_id,
                            ToolResultPart(id=entry.row_call_id, output=_PARK_STOPPED_REFUSAL, error=True),
                        )
                    raise _GraphStopped
            except YieldToWorker as yld:
                # Two-phase park: the approval gate sat on a *yielding* tool. The operator APPROVED, so the bypassed
                # re-dispatch ran the real tool, which itself yields for its own event. Do NOT swallow this as a node
                # failure: re-record the node as a pending ToolCall on the NEW event key so the drain-until-empty check
                # below re-parks via _build_pending_park_yield().
                self._pending_toolcalls.append(
                    _PendingToolCall(
                        node_id=entry.node_id,
                        tool_call_id=yld.tool_call_id,
                        parked_event_key=yld.yielded.event_key,
                        arguments=entry.arguments,
                        tool_name=yld.yielded.tool_name,
                        resume_metadata=dict(
                            yld.yielded.resume_metadata or {}
                        ),
                        # the row the node wrote is still the one to answer, under the scoped id its first park stashed
                        scoped_tool_call_id=entry.scoped_tool_call_id,
                        row_call_id=entry.row_call_id,
                        deadline=wait_deadline(yld.yielded.timeout),
                    )
                )
                continue
            except _ToolApprovalRejected as rej:
                if entry.row_call_id is not None:
                    yield self._toolcall_answer_event(
                        entry.node_id, context, entry.row_call_id,
                        ToolResultPart(id=entry.row_call_id, output=str(rej), error=True),
                    )
                # Operator rejected, the approval timed out, or the approval was cancelled; stamp the node as a failure
                # with the specific ended_detail rej.ended_detail_code resolves.
                if self._settle_suppressed_failure(entry.node_id, str(rej), rej.ended_detail_code, context, node_states):
                    completed_ids.append(entry.node_id)
                    continue
                fail_out = NodeOutput(
                    text="",
                    parsed=None,
                    history=[],
                    iteration=context.iteration,
                    error=str(rej),
                    ended_detail=rej.ended_detail_code,
                )
                context.nodes[entry.node_id] = fail_out
                node_states[entry.node_id] = NodeRuntimeState(
                    status=NodeRuntimeStatus.FAILED,
                    last_run_iteration=context.iteration,
                    last_run_at=datetime.now(timezone.utc),
                    error=str(rej),
                )
                # Emit a terminal error event so taps see the rejection, then mark the graph failed.
                yield _GraphErrorEvent(  # type: ignore[misc]
                    code=rej.ended_detail_code,
                    message=str(rej),
                    node_id=entry.node_id,
                )
                # Balanced exit for this resumed node (parked-for-approval →
                # resumed → rejected). The superstep loop deferred this node's
                # exit on park; emit it here with status="failed".
                yield _GraphTransitionEvent(  # type: ignore[misc]
                    node_id=entry.node_id,
                    node_kind=self._node_kind_for(entry.node_id),
                    phase="exit",
                    status="failed",
                )
                await self._end_failed(iteration=context.iteration, node_states=node_states, ended_detail=rej.ended_detail_code, node_id=entry.node_id)
                return
            except Exception as exc:  # noqa: BLE001 -- map all to node failure
                if entry.row_call_id is not None:
                    yield self._toolcall_answer_event(
                        entry.node_id, context, entry.row_call_id,
                        ToolResultPart(id=entry.row_call_id, output=str(exc), error=True),
                    )
                if self._settle_suppressed_failure(entry.node_id, str(exc), "tool_execution_failed", context, node_states):
                    completed_ids.append(entry.node_id)
                    continue
                fail_out = NodeOutput(
                    text="",
                    parsed=None,
                    history=[],
                    iteration=context.iteration,
                    error=str(exc),
                    ended_detail="tool_execution_failed",
                )
                context.nodes[entry.node_id] = fail_out
                node_states[entry.node_id] = NodeRuntimeState(
                    status=NodeRuntimeStatus.FAILED,
                    last_run_iteration=context.iteration,
                    last_run_at=datetime.now(timezone.utc),
                    error=str(exc),
                )
                yield _GraphErrorEvent(  # type: ignore[misc]
                    code="tool_execution_failed",
                    message=str(exc),
                    node_id=entry.node_id,
                )
                # Balanced exit for this resumed node (parked → resumed →
                # failed). The superstep loop deferred this node's exit on
                # park; emit it here with status="failed".
                yield _GraphTransitionEvent(  # type: ignore[misc]
                    node_id=entry.node_id,
                    node_kind=self._node_kind_for(entry.node_id),
                    phase="exit",
                    status="failed",
                )
                await self._end_failed(iteration=context.iteration, node_states=node_states, ended_detail="tool_execution_failed", node_id=entry.node_id)
                return
            finally:
                reset_current_toolcall(call_token)
            if entry.row_call_id is not None:
                yield self._toolcall_answer_event(entry.node_id, context, entry.row_call_id, result)
            # Map the result through the same path as the normal
            # _stream_node ToolCall handler so schema-validation failures
            # surface consistently.
            mapped = await _map_toolcall_result(
                result, output_schema=node_def.output_schema
            )
            if mapped.error_code is not None:
                if self._settle_suppressed_failure(entry.node_id, mapped.error_message or mapped.error_code, mapped.error_code, context, node_states):
                    completed_ids.append(entry.node_id)
                    continue
                fail_out = NodeOutput(
                    text=mapped.text,
                    parsed=None,
                    history=[],
                    iteration=context.iteration,
                    error=mapped.error_message or mapped.error_code,
                    ended_detail=mapped.error_code,
                )
                context.nodes[entry.node_id] = fail_out
                node_states[entry.node_id] = NodeRuntimeState(
                    status=NodeRuntimeStatus.FAILED,
                    last_run_iteration=context.iteration,
                    last_run_at=datetime.now(timezone.utc),
                    error=mapped.error_message or mapped.error_code,
                )
                yield _GraphErrorEvent(  # type: ignore[misc]
                    code=mapped.error_code,
                    message=mapped.error_message or mapped.error_code,
                    node_id=entry.node_id,
                )
                # Balanced exit for this resumed node (parked → resumed →
                # failed schema-validation). The superstep loop deferred this
                # node's exit on park; emit it here with status="failed".
                yield _GraphTransitionEvent(  # type: ignore[misc]
                    node_id=entry.node_id,
                    node_kind=self._node_kind_for(entry.node_id),
                    phase="exit",
                    status="failed",
                )
                await self._end_failed(iteration=context.iteration, node_states=node_states, ended_detail=mapped.error_code, node_id=entry.node_id)
                return
            tc_out = NodeOutput(
                text=mapped.text,
                parsed=mapped.parsed,
                history=[],
                iteration=context.iteration,
            )
            self._apply_node_result(entry.node_id, _NodeDone(node_id=entry.node_id, output=tc_out, error=None), context, node_states)
            completed_ids.append(entry.node_id)

        # Resume the selected agent-node yields: continue each node's turn
        # with the human's answer / decision injected as the tool result.
        for ay in ay_pending:
            # Publish ay.node_id (already fan-out-instance- qualified, e.g. "worker[0]") for the duration of this node's
            # resume - a resumed turn's own tool calls can hit the approval gate again, and its event_key needs the same
            # disambiguation a fresh dispatch gets. See primer.graph._node_identity.
            token = set_current_graph_node_id(ay.node_id)
            try:
                try:
                    # _resume_agent_node is an async generator (forwards the resumed turn's own events instead of
                    # discarding them) -- its final NodeOutput can't ride its own `return`, so it lands in out_holder
                    # once the generator is fully drained. Forwarding each event on via our own `yield` here is what
                    # lets the resume-drain tap (worker/graph_resume.py) see them.
                    out_holder: dict = {}
                    # No delivered answer for the node's own approval gate: the decision (``toolcall_payload``) is applied by the node's own manager inside
                    # ``_resume_agent_node``, which runs the approved call or hands the model the rejection. It used to be answered here with an empty
                    # successful result whatever was decided.
                    async for _ev in self._resume_agent_node(ay, agent_tool_result, out_holder, decision=toolcall_payload):
                        yield _ev
                    out = out_holder["output"]
                except YieldToWorker as yld:
                    # The resumed node's OWN continuation yielded AGAIN: record it as pending on the NEW event key, so
                    # the check below re-parks. Must come before `except Exception`: YieldToWorker IS an Exception, and
                    # would become a node FAILURE there. The frames go along, or the next resume would skip the
                    # subagents in between. scoped_tool_call_id stays unset: the worker's re-park fills it in
                    # (stash_graph_scoped_ids).
                    from primer.worker.frames import frames_to_jsonable
                    nested_frames = list(getattr(yld, "frames", None) or [])
                    self._pending_agent_yields.append(
                        _PendingAgentYield(
                            node_id=ay.node_id,
                            tool_call_id=yld.tool_call_id,
                            event_key=yld.yielded.event_key,
                            tool_name=yld.yielded.tool_name,
                            resume_metadata=dict(yld.yielded.resume_metadata or {}),
                            llm_messages=list(yld.llm_messages or []),
                            iteration=ay.iteration,
                            frames=frames_to_jsonable(nested_frames) if nested_frames else [],
                            leaf=yld.yielded.to_jsonable() if nested_frames else None,
                            # The round the node waits in, as it now stands: unchanged when the parked call paused
                            # again, carried forward when a later call of the round asked to wait
                            # (``_resume_agent_node``), the new round of a continued turn that parked (its batch stamped
                            # it).
                            **ParkedRound.of_park(yld).stored_fields(),
                            # ... and, for a pause in the same round, the scoped ids of its calls that still wait, filtered by the resume
                            # (``_resume_agent_node``): not left to the drain's stash, which runs only with a tap. A new round's are
                            # looked up by that stash (its raw ids can repeat the old round's).
                            remaining_scoped_call_ids=dict(getattr(yld, "remaining_scoped_call_ids", None) or {}),
                            deadline=wait_deadline(yld.yielded.timeout),
                            # Compaction controls: the entry's own in-turn edits (not persisted: the prior turn never ended) plus this
                            # continuation's (stamped on the yield by _resume_agent_node).
                            context_edits=[*ay.context_edits, *list(getattr(yld, "context_edits", None) or [])],
                        )
                    )
                    continue
                except ToolWaitPark as twp:
                    # The resumed human-gate node's OWN continuation dispatched a claims batch before finishing
                    # (tool_calls_as_claims is on for this executor) - must come before `except Exception` below for the
                    # same loud-over-silent reason as the YieldToWorker arm above: ToolWaitPark is a plain Exception
                    # subclass, so an unwired catch site here would silently record this as a node FAILURE instead of a
                    # legitimate re-park.
                    self._pending_tool_waits.append(
                        _PendingToolWait(
                            node_id=ay.node_id,
                            outstanding_task_ids=list(
                                twp.outstanding_task_ids
                            ),
                            notifying_results=[
                                (scoped_id, result.model_dump(mode="json"))
                                for scoped_id, result in twp.notifying_results
                            ],
                            llm_messages=list(twp.llm_messages or []),
                            iteration=ay.iteration,
                            call_ids=dict(twp.call_ids),
                            after=dict(twp.after),
                            repeatable=sorted(twp.repeatable),
                            # Compaction controls: same carry-forward as this loop's YieldToWorker re-park.
                            context_edits=[*ay.context_edits, *list(getattr(twp, "context_edits", None) or [])],
                        )
                    )
                    continue
                except Exception as exc:  # noqa: BLE001 -- map to node failure
                    # A TurnStreamFailure means the LLM stream itself is why this resumed turn failed, and
                    # ended_detail_code always resolves to something usable, never None.
                    #
                    # Deliberately no _ToolApprovalRejected branch here - it cannot reach this loop. The only two raise
                    # sites (invoke_graph.py, worker/graph_resume.py) both gate on `agent_tool_result is None` before
                    # monkey-patching _dispatch_toolcall_with_bypass, which is called ONLY by the tc_pending loop above.
                    detail = (
                        exc.ended_detail_code
                        if isinstance(exc, (TurnStreamFailure, ToolTurnCapReached, TurnWallClockReached, InputTemplateError))
                        else "tool_execution_failed"
                    )
                    if self._settle_suppressed_failure(ay.node_id, str(exc), detail, context, node_states):
                        completed_ids.append(ay.node_id)
                        continue
                    fail_out = NodeOutput(
                        text="", parsed=None, history=[],
                        iteration=context.iteration, error=str(exc),
                        ended_detail=detail,
                    )
                    context.nodes[ay.node_id] = fail_out
                    node_states[ay.node_id] = NodeRuntimeState(
                        status=NodeRuntimeStatus.FAILED,
                        last_run_iteration=context.iteration,
                        last_run_at=datetime.now(timezone.utc),
                        error=str(exc),
                    )
                    yield _GraphErrorEvent(  # type: ignore[misc]
                        code=detail, message=str(exc),
                        node_id=ay.node_id,
                    )
                    # Balanced exit for this resumed agent-yield node (parked →
                    # resumed → failed). The superstep loop deferred this node's
                    # exit on park; emit it here with status="failed".
                    yield _GraphTransitionEvent(  # type: ignore[misc]
                        node_id=ay.node_id,
                        node_kind=self._node_kind_for(ay.node_id),
                        phase="exit",
                        status="failed",
                    )
                    await self._end_failed(iteration=context.iteration, node_states=node_states, ended_detail=detail, node_id=ay.node_id)
                    return
                self._apply_node_result(ay.node_id, _NodeDone(node_id=ay.node_id, output=out, error=None), context, node_states)
                completed_ids.append(ay.node_id)
            finally:
                reset_current_graph_node_id(token)

        # Resume the selected tool_wait entries: continue each ready node's turn with its assembled batch results
        # injected as the tool-role message. Given a tool-result message, _resume_agent_node only ever reads .node_id /
        # .llm_messages / .iteration off its ``pending`` argument - a ``_PendingToolWait`` duck-types into it directly,
        # no dedicated resume method needed.
        for tw in tw_pending:
            token = set_current_graph_node_id(tw.node_id)
            try:
                try:
                    out_holder = {}
                    tool_result_msg = Message(
                        role="tool",
                        parts=list((resolved_tool_wait or {})[tw.node_id]),
                    )
                    async for _ev in self._resume_agent_node(
                        tw, tool_result_msg, out_holder,
                    ):
                        yield _ev
                    out = out_holder["output"]
                except YieldToWorker as yld:
                    # The resumed node's own continuation hit a HUMAN gate (approval / ask_user). Re-record as a pending
                    # agent yield (not tool_wait): a co-pending human gate always wins the re-park choice below
                    # (_build_pending_park_exception), same as a first dispatch.
                    from primer.worker.frames import frames_to_jsonable
                    nested_frames = list(getattr(yld, "frames", None) or [])
                    self._pending_agent_yields.append(
                        _PendingAgentYield(
                            node_id=tw.node_id,
                            tool_call_id=yld.tool_call_id,
                            event_key=yld.yielded.event_key,
                            tool_name=yld.yielded.tool_name,
                            resume_metadata=dict(
                                yld.yielded.resume_metadata or {}
                            ),
                            llm_messages=list(yld.llm_messages or []),
                            iteration=tw.iteration,
                            frames=(
                                frames_to_jsonable(nested_frames)
                                if nested_frames else []
                            ),
                            leaf=(
                                yld.yielded.to_jsonable()
                                if nested_frames else None
                            ),
                            # The round the continued turn parked in, as its batch stamped it.
                            **ParkedRound.of_park(yld).stored_fields(),
                            deadline=wait_deadline(yld.yielded.timeout),
                            # Compaction controls: same carry-forward as the ay_pending loop's re-park (the entry's un-persisted edits plus this continuation's).
                            context_edits=[*tw.context_edits, *list(getattr(yld, "context_edits", None) or [])],
                        )
                    )
                    continue
                except ToolWaitPark as twp:
                    # The resumed node's own continuation dispatched ANOTHER claims batch before finishing (a second
                    # tool-calling round in the same multi-turn node) - re-record as a pending tool_wait so the
                    # drain-until-empty check below re-parks on it. The worker-layer resume adapter
                    # (worker/graph_resume.py's resume_graph_from_checkpoint) explicitly materializes rows for this
                    # repark's own pending_tool_waits via the SAME shared materialize_pending_tool_wait_rows helper
                    # dispatch.py's own park catches use.
                    self._pending_tool_waits.append(
                        _PendingToolWait(
                            node_id=tw.node_id,
                            outstanding_task_ids=list(
                                twp.outstanding_task_ids
                            ),
                            notifying_results=[
                                (scoped_id, result.model_dump(mode="json"))
                                for scoped_id, result in twp.notifying_results
                            ],
                            llm_messages=list(twp.llm_messages or []),
                            iteration=tw.iteration,
                            call_ids=dict(twp.call_ids),
                            after=dict(twp.after),
                            repeatable=sorted(twp.repeatable),
                            # Compaction controls: same carry-forward as this loop's YieldToWorker re-park.
                            context_edits=[*tw.context_edits, *list(getattr(twp, "context_edits", None) or [])],
                        )
                    )
                    continue
                except Exception as exc:  # noqa: BLE001 -- map to node failure
                    # A TurnStreamFailure means the LLM stream itself is why this resumed tool_wait node failed, not a
                    # tool.
                    #
                    # Also deliberately no _ToolApprovalRejected branch, same reason as ay_pending above: this loop
                    # resumes via _resume_agent_node, which never calls _dispatch_toolcall_with_bypass - the only method
                    # the two _rejecting_dispatch monkeypatches (invoke_graph.py, worker/graph_resume.py) ever replace.
                    detail = (
                        exc.ended_detail_code
                        if isinstance(exc, (TurnStreamFailure, ToolTurnCapReached, TurnWallClockReached, InputTemplateError))
                        else "tool_execution_failed"
                    )
                    if self._settle_suppressed_failure(tw.node_id, str(exc), detail, context, node_states):
                        completed_ids.append(tw.node_id)
                        continue
                    fail_out = NodeOutput(
                        text="", parsed=None, history=[],
                        iteration=context.iteration, error=str(exc),
                        ended_detail=detail,
                    )
                    context.nodes[tw.node_id] = fail_out
                    node_states[tw.node_id] = NodeRuntimeState(
                        status=NodeRuntimeStatus.FAILED,
                        last_run_iteration=context.iteration,
                        last_run_at=datetime.now(timezone.utc),
                        error=str(exc),
                    )
                    yield _GraphErrorEvent(  # type: ignore[misc]
                        code=detail, message=str(exc),
                        node_id=tw.node_id,
                    )
                    yield _GraphTransitionEvent(  # type: ignore[misc]
                        node_id=tw.node_id,
                        node_kind=self._node_kind_for(tw.node_id),
                        phase="exit",
                        status="failed",
                    )
                    await self._end_failed(iteration=context.iteration, node_states=node_states, ended_detail=detail, node_id=tw.node_id)
                    return
                self._apply_node_result(tw.node_id, _NodeDone(node_id=tw.node_id, output=out, error=None), context, node_states)
                completed_ids.append(tw.node_id)
            finally:
                reset_current_graph_node_id(token)

        # graph_transition EXIT for each resumed node that finished this cycle. The superstep loop SKIPS the exit emit
        # when a node parks - this loop is that resume path. Status is derived from the node's stamped runtime state:
        # ENDED -> "completed", anything else (FAILED) -> "failed". Emitted before the re-park check so a node that
        # genuinely finished this cycle still gets its balanced exit even if a sibling re-parks.
        for nid in completed_ids:
            _rt = node_states.get(nid)
            _status = (
                "completed"
                if _rt is not None and _rt.status == NodeRuntimeStatus.ENDED
                else "failed"
            )
            yield _GraphTransitionEvent(  # type: ignore[misc]
                node_id=nid,
                node_kind=self._node_kind_for(nid),
                phase="exit",
                status=_status,
            )
            await self._log_resumed_node(nid, context.iteration, node_states, getattr(context.nodes.get(nid), "ended_detail", None))

        # Compute + fold THIS resume's own completed_ids' successors into self._ready_set BEFORE checking whether other
        # pending entries remain and re-parking - not after. A re-park exits via `raise` immediately below, so if the
        # edge-walk ran AFTER that check, a node's OWN successor would never be computed at all before the function
        # exits - A's whole downstream branch silently vanishes, invisible even to the checkpoint the re-park persists.
        if completed_ids:
            try:
                next_ready = await self._compute_next_ready(
                    set(completed_ids), context
                )
            except _RoutingFailed as exc:
                yield _GraphErrorEvent(  # type: ignore[misc]
                    code="routing_failed",
                    message=str(exc),
                    node_id=exc.source_node_id,
                )
                await self._end_failed(iteration=context.iteration, node_states=node_states, ended_detail="routing_failed")
                return
            except Exception as exc:  # noqa: BLE001 -- ConfigError or a raising router: never escapes
                # The main loop's own answer to an edge that cannot be evaluated: log it, remember why, end the run
                # ``failed`` with no detail. It used to leave this method as a raw exception and the thread was never
                # saved as ended.
                logger.warning(
                    "GraphExecutor: edge evaluation failed",
                    extra={"graph_id": self._graph.id, "error": str(exc)},
                )
                self._last_failure_text = f"edge evaluation failed: {exc}"
                await self._end_failed(iteration=context.iteration, node_states=node_states, ended_detail=None)
                return
            # Drain any fan-out plans spawned by the drained ToolCalls.
            next_ready |= self._drain_pending_fanout(context)
            # NOTE: context.iteration is bumped further down, only once we know this superstep is actually fully
            # drained. Do not move the bump up here: a still-partial resume must leave context.iteration untouched.
            #
            # Union, not replace: self._ready_set can already hold a successor folded in by an EARLIER partial resume of
            # this same drain that is neither settled NOR itself tracked in any pending list, so a bare assignment would
            # silently drop it.
            self._ready_set |= next_ready

        # Full concurrency: if other human-interaction nodes OR tool_wait batches (a fan-out sibling's batch can still
        # be mid-flight after a PARTIAL wake) are still pending, re-park on the remaining keys instead of advancing the
        # graph - self._ready_set already carries this resume's own fold (above), so the re-parked checkpoint does not
        # lose it.
        if (
            self._pending_toolcalls
            or self._pending_agent_yields
            or self._pending_tool_waits
        ):
            await self._save_state(
                iteration=context.iteration,
                node_states=node_states,
                status=SessionStatus.WAITING,
            )
            raise self._build_pending_park_exception()

        # AG-H2: a resumed instance can be the last of a drain_then_fail spec to report: fail the run as the main loop's drain check
        # does, after the park check as there. A failure already remembered wins, as in the main loop (which checks it first).
        if self._pending_ended_reason is None:
            drain_event = self._drain_then_fail_event()
            if drain_event is not None:
                yield drain_event  # type: ignore[misc]
                await self._end_failed(iteration=context.iteration, node_states=node_states, ended_detail="fanin_upstream_failed")
                return

        # This superstep is now confirmed fully drained (the pending-recheck
        # above did not re-park): bump context.iteration exactly once for
        # it here, not per partial resume - see the NOTE above the fold
        # block for why this can't live there.
        if completed_ids:
            context.iteration += 1

        # Persist the drained-state snapshot so observers can see the
        # ToolCalls finished before the next superstep starts.
        await self._save_state(
            iteration=context.iteration,
            node_states=node_states,
            status=SessionStatus.RUNNING,
        )

        # aclosing: a consumer that closes this generator cancels the node tasks NOW, in the closing task, not whenever the loop's finalizer gets scheduled.
        try:
            async with contextlib.aclosing(self._run_superstep_loop(
                context=context,
                node_states=node_states,
                ended_reason_in=self._pending_ended_reason,
                ended_detail_in=self._pending_ended_detail,
            )) as steps:
                async for ev in steps:
                    yield ev
        except (GeneratorExit, asyncio.CancelledError):
            await self._save_cancelled(context, node_states)
            raise

    # ---- Subclass hooks --------------------------------------------------

    @abstractmethod
    async def _load_node_history(self, node_id: str) -> list[Message]:
        """Return the accumulated message history for ``node_id``."""

    @abstractmethod
    async def _persist_node_turn(
        self,
        node_id: str,
        iteration: int,
        new_messages: list[Message],
        *,
        context_edits: list[dict[str, Any]] | None = None,
    ) -> None:
        """Append ``new_messages`` to the node's history.

        ``context_edits`` (compaction controls): the node's FULL soft-compaction
        edit list (HistoryEdit dicts) to store beside the node's messages,
        replacing whatever is stored; ``None`` (the default) stores nothing,
        which is every turn of every agent without ``soft_compaction``."""

    @abstractmethod
    async def _load_node_context_edits(self, node_id: str) -> list[dict[str, Any]]:
        """The node's stored soft-compaction edits (HistoryEdit dicts); empty when it never made one."""

    @abstractmethod
    async def _save_state(
        self,
        *,
        iteration: int,
        node_states: dict[str, NodeRuntimeState],
        status: SessionStatus,
        ended_reason: str | None = None,
        ended_detail: str | None = None,
    ) -> None:
        """Persist graph-level state between supersteps."""

    async def _end_failed(
        self,
        *,
        iteration: int,
        node_states: dict[str, NodeRuntimeState],
        ended_detail: str | None,
        node_id: str | None = None,
    ) -> None:
        """Persist ``ENDED/failed`` AND expose the outcome: the failure exits of :meth:`resume_from_checkpoint`.

        The main loop sets ``_last_ended_reason`` / ``_last_ended_detail`` at its tail, and ``last_done_reason`` reports
        from them. The early exits of a resume leave through ``return`` and never reach that tail. Every such exit calls
        this, so a new one cannot forget. ``end_graph``'s record is the ONLY reader of a resumed executor's outcome.
        """
        self._last_ended_reason = "failed"
        self._last_ended_detail = ended_detail
        if node_id is not None:
            await self._log_resumed_node(node_id, iteration, node_states, ended_detail)
        await self._save_state(
            iteration=iteration,
            node_states=node_states,
            status=SessionStatus.ENDED,
            ended_reason="failed",
            ended_detail=ended_detail,
        )

    async def _log_resumed_node(
        self,
        nid: str,
        iteration: int,
        node_states: dict[str, NodeRuntimeState],
        ended_detail: str | None,
    ) -> None:
        """The per-node completed / failed turn-log record of a node the resume settled: the main loop writes it for the
        nodes it runs.

        The node's start was logged before it parked, so there is no duration to report (0) and no superstep id.
        """
        w = self._node_turn_logs.get(nid)
        if w is None:
            w = self._node_turn_logs[nid] = self._turn_log_factory(nid)
        rt = node_states.get(nid)
        now = datetime.now(timezone.utc)
        if rt is not None and rt.status == NodeRuntimeStatus.ENDED:
            event: TurnLogCompleted | TurnLogFailed = TurnLogCompleted(seq=0, ts=now, node_id=nid, iteration=iteration)
        else:
            event = TurnLogFailed(seq=0, ts=now, node_id=nid, iteration=iteration, error=ProblemDetails(
                type="/errors/graph-node-failed", title="Graph node failed", status=500,
                detail=redact_credentials(rt.error if rt is not None and rt.error else "node failed"),
                extensions={"ended_detail": ended_detail},
            ))
        await _safe_graph_turn_log(w, event)

    async def _save_cancelled(
        self,
        context: GraphContext,
        node_states: dict[str, NodeRuntimeState],
    ) -> None:
        """A run closed or cancelled mid-flight is saved ENDED/cancelled, not left RUNNING. Best effort: the close or
        cancel goes on regardless.

        The cut superstep contributes nothing: the workspace executor saves the run as of its last commit, without this
        superstep's buffered node turns, exactly what a hard crash at the same point leaves; a reclaim runs it again
        whole.
        """
        if getattr(self, "_last_ended_reason", None) is not None:
            return
        try:
            self._saving_cut = True
            try:
                await self._save_state(
                    iteration=context.iteration,
                    node_states=node_states,
                    status=SessionStatus.ENDED,
                    ended_reason="cancelled",
                )
            finally:
                self._saving_cut = False
        except Exception:  # noqa: BLE001 -- must not mask the close or the cancel it runs for
            logger.warning("GraphExecutor: could not save the cancelled run", extra={"graph_id": self._graph.id}, exc_info=True)

    async def _fold_successors_before_park(
        self,
        settled: set[str],
        context: GraphContext,
    ) -> "_GraphErrorEvent | None":
        """Fold the successors of the nodes that settled in a superstep about to park into ``_ready_set``.

        The park raises before the main loop walks the superstep's edges, and the resume walks only the RESUMED nodes'
        edges, so a sibling that finished beside the park would lose its whole branch and a FanOut its instances. Folded
        here, the checkpoint carries them. An edge that cannot be routed does not lose the park: the run ends ``failed``
        once the park is answered, and the routing error event is returned for the caller to emit.
        """
        if not settled:
            return None
        try:
            next_ready = await self._compute_next_ready(settled, context)
        except _RoutingFailed as exc:
            logger.warning(
                "GraphExecutor: routing failed",
                extra={"graph_id": self._graph.id, "node_id": exc.source_node_id, "error": str(exc)},
            )
            if self._pending_ended_reason is None:
                self._pending_ended_reason = "failed"
                self._pending_ended_detail = "routing_failed"
            return _GraphErrorEvent(code="routing_failed", message=str(exc), node_id=exc.source_node_id)
        except Exception as exc:  # noqa: BLE001 -- ConfigError or a raising router: fail the run after the park, never lose the park to it
            logger.warning(
                "GraphExecutor: edge evaluation failed",
                extra={"graph_id": self._graph.id, "error": str(exc)},
            )
            self._last_failure_text = f"edge evaluation failed: {exc}"
            if self._pending_ended_reason is None:
                self._pending_ended_reason = "failed"
            return None
        next_ready |= self._drain_pending_fanout(context)
        self._ready_set |= next_ready
        return None

    def _drain_pending_fanout(self, context: GraphContext) -> set[str]:
        """Register the staged fan-out instances and return their ids for the next ready set (the three drain sites:
        loop tail, resume, park).

        A target fanned out again (a loop-back) starts over: its old aggregator list is dropped and its expected count
        is this drain's, so its FanIn waits for and reads only this pass's copies.
        """
        admitted: set[str] = set()
        counts: dict[str, int] = {}
        for fanout_id, instances in list(self._pending_fanout.items()):
            for inst in instances:
                self._fanout_instances[inst.synthesized_id] = inst
                admitted.add(inst.synthesized_id)
                counts[inst.target_node_id] = counts.get(inst.target_node_id, 0) + 1
            del self._pending_fanout[fanout_id]
        for target, n in counts.items():
            context.nodes.pop(target, None)
            self._fanout_target_expected_count[target] = n
        return admitted

    def _suppressing_drain(self, nid: str) -> "tuple[FanOutSpec, _FanoutDrainState] | None":
        """The spec and drain state that suppress ``nid``'s failure: a fan-out instance whose spec is not ``fail_fast``.

        ``None`` when the failure fails the run: not an instance, a ``fail_fast`` spec, or no drain state to count it
        in.
        """
        inst_spec = self._instance_to_spec.get(nid)
        if inst_spec is None or inst_spec[1].on_failure == "fail_fast":
            return None
        fanout_id, spec = inst_spec
        drain_key = f"{fanout_id}__{spec.target_node_id or ''}"
        # Fall back to scanning when the spec is a tee (target
        # is in target_node_ids and nid identifies one of them).
        if drain_key not in self._fanout_drain_state:
            # Recover the target id from the synthesized id's
            # _FanoutInstance entry (tee path: synthesized_id ==
            # target_node_id; broadcast/map: target_node_id is
            # the bare target).
            inst_lookup = self._fanout_instances.get(nid)
            if inst_lookup is not None:
                drain_key = f"{fanout_id}__{inst_lookup.target_node_id}"
        drain = self._fanout_drain_state.get(drain_key)
        return None if drain is None else (spec, drain)

    def _apply_node_result(
        self,
        nid: str,
        done: "_NodeDone | None",
        context: GraphContext,
        node_states: dict[str, NodeRuntimeState],
    ) -> bool:
        """Settle one node's result into the run: its state, its output, a fan-out instance's aggregator slot and drain count.

        The main loop calls it for every node of a superstep that did not park, the resume for every node it resumes (AG-H2: a resumed
        instance used to reach neither the aggregator, the drain count nor its spec's ``on_failure`` policy). Returns True when the node
        failed and nothing suppresses it, so the caller fails the run; a failure its fan-out spec suppresses returns False.
        """
        # Every branch reached from here on settles this node ONE way or another - an ordinary FAILED, a
        # suppressed-fanout FAILED, or ENDED (a park never reaches here). Discard at the write site instead of tracking
        # a second exclusion set to subtract later - see self._ready_set's own docstring in __init__.
        self._ready_set.discard(nid)
        if done is None or done.error is not None:
            err_text = (
                str(done.error) if done is not None else "no result"
            )
            node_states[nid] = NodeRuntimeState(
                status=NodeRuntimeStatus.FAILED,
                last_run_iteration=context.iteration,
                last_run_at=datetime.now(timezone.utc),
                error=err_text,
            )
            # When this failed node is a fan-out instance whose spawning spec has on_failure != fail_fast, SUPPRESS the
            # immediate failure: bump the drain state and let the superstep continue. For ``collect`` we also stamp
            # NodeOutput.error and append to the aggregator.
            suppressing = self._suppressing_drain(nid)
            if suppressing is None:
                return True
            spec, drain = suppressing
            drain.completed_count += 1
            drain.any_failed = True
            if drain.first_failure is None:
                drain.first_failure = (
                    nid, done.ended_detail or "node_failed",  # type: ignore[union-attr]
                )
            # ``collect`` mode: stamp NodeOutput.error so
            # downstream FanIn templates can branch on n.error,
            # and append to the aggregator list so the FanIn
            # ready-set still counts the failed instance.
            if spec.on_failure == "collect":
                fail_output = NodeOutput(
                    text="",
                    parsed=None,
                    history=[],
                    iteration=context.iteration,
                    error=(
                        str(done.error)
                        if done is not None and done.error is not None
                        else (done.ended_detail if done else "node_failed")
                    ),
                    ended_detail=(
                        done.ended_detail
                        if done is not None and done.ended_detail is not None
                        else "node_failed"
                    ),
                )
                context.nodes[nid] = fail_output
                inst_obj = self._fanout_instances.get(nid)
                if inst_obj is not None:
                    agg = context.nodes.get(inst_obj.target_node_id)
                    agg_list: list[NodeOutput | None] = (
                        list(agg) if isinstance(agg, list) else []  # type: ignore[arg-type]
                    )
                    if inst_obj.fanout_index is not None:
                        target_len = inst_obj.fanout_index + 1
                        while len(agg_list) < target_len:
                            agg_list.append(None)
                        agg_list[inst_obj.fanout_index] = fail_output
                    else:
                        # tee: append (no leading-None pad).
                        agg_list.append(fail_output)
                    # Keep the list positionally aligned: a slot
                    # that has not reported yet stays ``None`` at
                    # its own index. Compacting here would shift
                    # later results onto the wrong index and make
                    # the FanIn ready-set undercount. The FanIn
                    # template / consumer reads by position.
                    context.nodes[inst_obj.target_node_id] = agg_list
            return False
        if done.output is not None:
            context.nodes[nid] = done.output
            # Fan-out instance: also append to the aggregator list at
            # the target's bare id, preserving index order via
            # pad-with-None for out-of-order completion.
            inst = self._fanout_instances.get(nid)
            if inst is not None:
                agg = context.nodes.get(inst.target_node_id)
                agg_list = list(agg) if isinstance(agg, list) else []  # type: ignore[arg-type]
                if inst.fanout_index is not None:
                    # Indexed (broadcast/map): place at its own slot,
                    # padding with None for out-of-order completion.
                    target_len = inst.fanout_index + 1
                    while len(agg_list) < target_len:
                        agg_list.append(None)
                    agg_list[inst.fanout_index] = done.output
                else:
                    # tee: one run per named target -> just append.
                    # Padding here would leave a leading None
                    # (nodes.<target>[0] == None).
                    agg_list.append(done.output)
                # Keep the list positionally aligned (see the collect
                # path above): an instance that has not reported stays
                # ``None`` at its index; never compact, or later
                # results shift onto the wrong index.
                context.nodes[inst.target_node_id] = agg_list
                # Count successful instances against the drain state too so drain_then_fail / collect modes know when
                # every sibling has reported in.
                inst_spec_ok = self._instance_to_spec.get(nid)
                if inst_spec_ok is not None:
                    fanout_id_ok, spec_ok = inst_spec_ok
                    drain_key_ok = (
                        f"{fanout_id_ok}__{inst.target_node_id}"
                    )
                    drain_ok = self._fanout_drain_state.get(drain_key_ok)
                    if drain_ok is not None:
                        drain_ok.completed_count += 1
        node_states[nid] = NodeRuntimeState(
            status=NodeRuntimeStatus.ENDED,
            last_run_iteration=context.iteration,
            last_run_at=datetime.now(timezone.utc),
        )
        return False

    def _drain_then_fail_event(self) -> "_GraphErrorEvent | None":
        """``drain_then_fail``: once every instance of a (FanOut, target) pair has reported and any failed, the run
        fails.

        The terminal error event to emit, naming the first failed instance; ``None`` while no such spec has fully
        drained. Every drain state is checked because several FanOut specs can target different ids; the first one that
        signals failure wins.
        """
        for drain in self._fanout_drain_state.values():
            if (
                drain.on_failure == "drain_then_fail"
                and drain.any_failed
                and drain.completed_count >= drain.expected_count
                and drain.first_failure is not None
            ):
                failed_nid, _failed_detail = drain.first_failure
                return _GraphErrorEvent(
                    code="fanin_upstream_failed",
                    message=(
                        f"fan-out worker {failed_nid!r} failed; aborting "
                        "after draining sibling workers"
                    ),
                    node_id=failed_nid,
                )
        return None

    def _settle_suppressed_failure(
        self,
        nid: str,
        error: str,
        ended_detail: str,
        context: GraphContext,
        node_states: dict[str, NodeRuntimeState],
    ) -> bool:
        """A resumed node's failure that its fan-out spec suppresses (``collect``, ``drain_then_fail``): settle it as the main loop does and return True.

        False, changing nothing, when the failure fails the run; the resume arm then fails it as before (AG-H2).
        """
        if self._suppressing_drain(nid) is None:
            return False
        self._apply_node_result(nid, _NodeDone(node_id=nid, output=None, error=error, ended_detail=ended_detail), context, node_states)
        return True

    async def _build_sub_executor(
        self,
        parent_node: _GraphNodeRef,
        sub_graph: Graph,
        *,
        instance_suffix: str = "",
    ) -> "_BaseGraphExecutor":
        """Build a child executor for a subgraph node.

        ``instance_suffix`` disambiguates concurrent fan-out instances of the SAME subgraph node so their child state
        does not collide; it is empty for a plain subgraph node. Default raises :class:`ConfigError`.
        """
        raise ConfigError(
            f"subgraph node {parent_node.id!r} not supported by "
            f"{type(self).__name__}: subclass must override _build_sub_executor"
        )

    async def _dispatch_toolcall(
        self,
        node: "_ToolCallNode",
        arguments: dict[str, Any],
    ) -> "ToolResultPart":
        """Dispatch a ToolCall node's tool. Default raises NotImplementedError.

        Concrete executors override: ``WorkspaceGraphExecutor`` wires the workspace session's
        :class:`ToolExecutionManager`; ``GraphExecutor`` exposes a ``tool_dispatcher`` constructor arg for tests /
        non-workspace callers that supply their own dispatch surface.
        """
        raise NotImplementedError(
            f"_dispatch_toolcall must be overridden to invoke tool "
            f"{node.tool_id!r}"
        )

    async def _dispatch_toolcall_with_bypass(
        self,
        node: "_ToolCallNode",
        arguments: dict[str, Any],
        inner_call: dict[str, Any] | None = None,
    ) -> "ToolResultPart":
        """Re-dispatch a previously-yielded ToolCall with ``bypass_approval=True``, invoked by
        :meth:`resume_from_checkpoint` to drain pending ToolCalls after operator approval, skipping the approval gate so
        the tool's underlying handler runs directly.

        Default implementation falls back to :meth:`_dispatch_toolcall` (no bypass); subclasses with a real
        approval-aware dispatch surface should override to thread ``bypass_approval=True`` through. ``inner_call`` is
        the call the gate was raised for inside the node's dispatch: an executor that can run it runs THAT, not the
        node's own.
        """
        return await self._dispatch_toolcall(node, arguments)

    # ---- Public surface --------------------------------------------------

    # ---- Reclaim resume -------------------------------------------------

    def bind_run_id(self, run_id: str) -> None:
        """Key this executor's persisted state to the run ``run_id``.

        ``invoke`` resumes the persisted state only when it was written by the same run: a worker's reclaim of the turn.
        A new turn, a reopen or a restart of the session (the worker binds the row's invocation and turn), a ``graph``
        node that runs again, or another ``invoke_graph`` call starts fresh.
        """
        self._run_id = run_id

    def _node_run_key(self, node_id: str, iteration: int) -> str:
        """The key of one execution of ``node_id`` in this run (see :class:`primer.graph._node_identity.NodeRun`)."""
        return f"{self._run_id}/{node_id}@{iteration}"

    async def _load_persisted_state(self) -> "dict[str, Any] | None":
        """The persisted state payload for this executor's state subtree, or None.

        Executors without a persisted state subtree (the in-memory ``GraphExecutor``) return None and always run fresh
        from Begin. :class:`WorkspaceGraphExecutor` returns the ``state.json`` it writes at every superstep boundary,
        which a fresh executor of the same graph session reads when the claim loop reclaims a dead turn.
        """
        return None

    @staticmethod
    def _persistable_outputs(nodes: dict) -> dict:
        """The ``GraphContext.nodes`` mapping serialised for state.json.

        History is dropped: resume never reads ``context.nodes[...].history`` - a node's prompt comes from its own
        messages.jsonl. Re-persisting every completed node's full history at every superstep boundary would grow the
        commit quadratically.
        """

        def _dump(out: NodeOutput) -> dict:
            raw = out.model_dump(mode="json")
            raw["history"] = []
            return raw

        persisted: dict = {}
        for nid, value in nodes.items():
            if isinstance(value, list):
                persisted[nid] = [None if x is None else _dump(x) for x in value]
            elif value is not None:
                persisted[nid] = _dump(value)
        return persisted

    def _restore_persisted_context(self, persisted: "dict[str, Any]") -> GraphContext:
        """The ``GraphContext`` a resume seeds the loop with, from state.json."""
        nodes: dict[str, NodeOutput | list[NodeOutput | None]] = {}
        for nid, value in (persisted.get("outputs") or {}).items():
            if isinstance(value, list):
                nodes[nid] = [
                    None if x is None else NodeOutput.model_validate(x)
                    for x in value
                ]
            else:
                nodes[nid] = NodeOutput.model_validate(value)
        if persisted.get("initial_input_kind") == "messages":
            initial_input: Any = [
                Message.model_validate(m) for m in (persisted.get("initial_input") or [])
            ]
        else:
            initial_input = persisted.get("initial_input")
        return GraphContext(
            initial_input=initial_input,
            iteration=int(persisted.get("iteration", 0)),
            nodes=nodes,
            ctx=self._execution_context,
        )

    def _terminal_reemit_events(self, context: GraphContext, persisted: "dict[str, Any]") -> list:
        """The terminal events a no-op reclaim of a finished run re-emits.

        A non-session-owning executor (a subgraph node's or ``invoke_graph``'s child) re-emits its End outputs so a
        re-running parent node re-derives the same NodeOutput the original run produced; the session owner re-emits
        nothing - its session log already holds the terminal record.
        """
        if persisted.get("ended_reason") != "completed":
            return []
        if getattr(self, "_owns_session_lifecycle", True):
            return []
        events: list = []
        for nid in sorted(self._nodes_by_id):
            if not isinstance(self._nodes_by_id[nid], _EndNode):
                continue
            out = context.nodes.get(nid)
            if isinstance(out, NodeOutput):
                events.append(
                    _GraphEndOutputEvent(text=out.text, parsed=out.parsed, end_node_id=nid)
                )
        return events

    async def invoke(
        self,
        messages: "list[Message] | Any",
    ) -> AsyncIterator[StreamEvent]:
        """Execute the graph; stream events live as they happen.

        Concurrent nodes within a superstep stream their events through a shared :class:`asyncio.Queue`; the caller sees
        events in arrival order, interleaved across nodes. Each event is wrapped in
        :class:`ExtendedEvent(_GraphNodeEvent(...))` carrying the ``node_id`` and ``iteration`` so consumers can
        demultiplex.

        ``messages`` is a message list or any JSON value (the graph's input). A reclaimed turn continues from the
        ``state.json`` its OWN run wrote (``bind_run_id``), with exactly the superstep the dead worker would have run
        next; any other run starts fresh, and a finished run does nothing more.
        """
        persisted = await self._load_persisted_state()
        if persisted is None:
            node_states: dict[str, NodeRuntimeState] = {
                n.id: NodeRuntimeState(status=NodeRuntimeStatus.PENDING)
                for n in self._graph.nodes
            }
            # Preserve non-list inputs verbatim so Begin can materialise its
            # NodeOutput from dict / str / Any.
            if isinstance(messages, list):
                initial_input: Any = list(messages)
            else:
                initial_input = messages
            context = GraphContext(
                initial_input=initial_input,
                iteration=0,
                nodes={},
                ctx=self._execution_context,
            )
            ready: set[str] = {_resolve_initial_ready_node(self._graph)}
            self._max_iter_routed = False
            self._pending_ended_reason = None
            self._pending_ended_detail = None
        else:
            context = self._restore_persisted_context(persisted)
            node_states = {
                nid: NodeRuntimeState.model_validate(raw)
                for nid, raw in (persisted.get("node_states") or {}).items()
            }
            if (
                persisted.get("status") == SessionStatus.ENDED.value
                and persisted.get("ended_reason") not in (None, "cancelled")
            ):
                # The run finished before the worker died: nothing more runs. Expose the persisted outcome and re-emit
                # the End outputs a child's re-running parent node needs.
                #
                # The reason must be a real outcome (X3.8): an ENDED state with no reason is not a finished run --
                # falling through makes the resume logic answer resume_state_incomplete instead of exposing a None
                # outcome the status mapper would read as a clean stop (a silent false success).
                self._context = context
                self._node_states = node_states
                self._ready_set = set()
                self._admitted = set(context.nodes.keys())
                self._last_ended_reason = persisted.get("ended_reason")
                self._last_ended_detail = persisted.get("ended_detail")
                for ev in self._terminal_reemit_events(context, persisted):
                    yield ev
                return
            ready = set(persisted.get("ready_set") or [])
            self._restore_fanout_bookkeeping(persisted)
            self._max_iter_routed = bool(persisted.get("max_iter_routed", False))
            self._pending_ended_reason = persisted.get("pending_ended_reason")
            self._pending_ended_detail = persisted.get("pending_ended_detail")
            if not ready and self._pending_ended_reason is None:
                # Nothing to run and no outcome decided: a resume never reports
                # ``completed`` for a run whose End did not run.
                self._pending_ended_reason = "failed"
                self._pending_ended_detail = "resume_state_incomplete"
                yield _GraphErrorEvent(  # type: ignore[misc]
                    code="resume_state_incomplete",
                    message="the persisted run state names nothing left to run and no outcome; the run cannot be resumed",
                    node_id=None,
                )
        # Expose mid-flight state on the executor so :meth:`snapshot_state` can capture it the moment a ToolCall yields
        # for approval. Kept in sync after every superstep boundary (and after applying per-node results).
        self._context = context
        self._ready_set = ready
        self._node_states = node_states
        # restore_state's own seeding rule (a resumed executor must not
        # forget that a settled source with a persisted output must gate a
        # downstream FanIn): the frontier plus every completed node.
        self._admitted = set(ready) | set(context.nodes.keys())

        try:
            async with contextlib.aclosing(self._run_superstep_loop(
                context=context,
                node_states=node_states,
                ended_reason_in=self._pending_ended_reason,
                ended_detail_in=self._pending_ended_detail,
            )) as steps:
                async for ev in steps:
                    yield ev
        except _GraphStopped:
            await self.save_stopped()
            if self._interrupt_event is None:
                raise                   # to the call or the resume that runs it
        except (GeneratorExit, asyncio.CancelledError):
            await self._save_cancelled(context, node_states)
            raise

    async def _run_superstep_loop(
        self,
        *,
        context: GraphContext,
        node_states: dict[str, NodeRuntimeState],
        ended_reason_in: str | None,
        ended_detail_in: str | None,
    ) -> AsyncIterator[StreamEvent]:
        """Pregel superstep loop, extracted so :meth:`resume_from_checkpoint` can re-enter at the same point after the
        approval-yield round-trip.

        ``context``, ``node_states`` are passed by reference so the snapshot path always sees up-to-date state.
        """
        ended_reason = ended_reason_in
        ended_detail = ended_detail_in

        while self._ready_set:
            # A failure discovered in an EARLIER superstep (this call, or a prior resume of the SAME park) is sticky -
            # seeded via ended_reason_in from self._pending_ended_reason. fail_fast means STOP, not just
            # eventually-report-correctly: once seeded, do not admit self._ready_set's contents for a fresh dispatch.
            #
            # `break`, not `return` - a `return` would skip the post-loop tail below, silently stranding the run in a
            # state a parent can't observe as failed and never persisting the terminal row.
            if ended_reason is not None:
                break

            # Cycle bound check. A capped run ends ``max_iterations_exceeded``, with the code in ended_detail, and every
            # reader of the outcome treats that as a failure. After the reroute an acyclic finishing tail ends within
            # len(graph.nodes) supersteps; a landing node inside a cycle would loop for ever, so past that bound the run
            # ends ``max_iterations_exceeded`` after all.
            cap = self._graph.max_iterations
            if cap is not None and context.iteration >= cap and not (
                self._max_iter_routed and context.iteration < cap + len(self._graph.nodes)
            ):
                route_to = self._graph.on_max_iterations
                if not self._max_iter_routed and route_to is not None and route_to in self._nodes_by_id:
                    # Graceful landing: route once to the configured node
                    # (typically a finalize/report node) instead of failing.
                    # ``_max_iter_routed`` keeps the cap from re-tripping while
                    # the (acyclic) finalize tail runs to an End.
                    self._max_iter_routed = True
                    logger.warning(
                        "graph %s hit max_iterations=%s; routing to "
                        "on_max_iterations=%r instead of failing",
                        self._graph.id, self._graph.max_iterations, route_to,
                    )
                    # Deliberate hard reset, not a union: this reroute
                    # abandons the normal graph flow entirely (whatever
                    # was in self._ready_set before is no longer wanted)
                    # in favour of jumping straight to one finalize node -
                    # unlike every other self._ready_set mutation in this
                    # method, which is additive/incremental.
                    self._ready_set = {route_to}
                    self._admitted.add(route_to)
                    continue
                yield _GraphErrorEvent(  # type: ignore[misc]
                    code="max_iterations_exceeded",
                    message=f"graph ran for {context.iteration} iterations",
                    node_id=None,
                )
                ended_reason = "max_iterations_exceeded"
                ended_detail = "max_iterations_exceeded"
                break

            # Mark all ready nodes RUNNING and snapshot state. Emit one graph_transition ENTER per node so the session
            # log records the node boundary. The event flows through translate_stream_event ->
            # WorkspaceMessageWriter.append on the same append+tick path every other record uses; no extra tick
            # publisher. node_kind comes from the resolved node def's ``kind`` discriminator. Sorted for deterministic
            # stream order.
            self._raise_if_stopped()        # no new superstep after a Stop
            for nid in sorted(self._ready_set):
                node_states[nid] = NodeRuntimeState(
                    status=NodeRuntimeStatus.RUNNING,
                    last_run_iteration=context.iteration,
                    last_run_at=datetime.now(timezone.utc),
                )
                yield _GraphTransitionEvent(  # type: ignore[misc]
                    node_id=nid,
                    node_kind=self._node_kind_for(nid),
                    phase="enter",
                    status=None,
                )
            await self._save_state(
                iteration=context.iteration,
                node_states=node_states,
                status=SessionStatus.RUNNING,
            )

            # Emit superstep_started + open per-node writers. Stamped on
            # ``self._current_superstep_id`` so child node writers can
            # carry the same id.
            superstep_id = f"ss-{context.iteration}-{uuid.uuid4().hex[:6]}"
            self._current_superstep_id = superstep_id
            ss_started_at = datetime.now(timezone.utc)
            await _safe_graph_turn_log(
                self._graph_turn_log,
                TurnLogSuperstepStarted(
                    seq=0,
                    ts=ss_started_at,
                    iteration=context.iteration,
                    superstep_id=superstep_id,
                    ready_node_ids=sorted(self._ready_set),
                ),
            )

            # Run all ready nodes concurrently. Each pushes its events live to the shared queue; we drain them as they
            # arrive and yield to the caller. _NodeDone sentinels track completion + per-node final result.
            #
            # Multi-End independent termination: every End fires independently when reached. The outer loop terminates
            # naturally when the ready set drains AND no nodes are in-flight; the sort here is kept purely for
            # deterministic stream ordering.
            ready_ordered = sorted(self._ready_set)
            queue: "asyncio.Queue[StreamEvent | _NodeDone | _ToolDispatchBarrier]" = (
                asyncio.Queue()
            )

            # Per-node turn-log writers + start timestamps. Writers
            # are cached on self._node_turn_logs so a node that fires
            # in multiple supersteps keeps the same monotonic seq
            # stream; the cache miss path is the only one that calls
            # the factory. Closing is deferred to end-of-run.
            node_started_at: dict[str, datetime] = {}
            for nid in ready_ordered:
                w = self._node_turn_logs.get(nid)
                if w is None:
                    w = self._turn_log_factory(nid)
                    self._node_turn_logs[nid] = w
                started_at = datetime.now(timezone.utc)
                node_started_at[nid] = started_at
                await _safe_graph_turn_log(
                    w,
                    TurnLogStarted(
                        seq=0,
                        ts=started_at,
                        node_id=nid,
                        iteration=context.iteration,
                        superstep_id=superstep_id,
                        model=None,
                        input_message_count=0,
                    ),
                )

            # Per-superstep admission bound (BE5). All ready nodes still run - the semaphore only caps how many execute
            # *at once* so a wide fan-out can't spawn unbounded concurrent agent tasks. Nodes in a superstep are
            # independent, so bounding to >=1 never deadlocks.
            #
            # A slot is taken BEFORE its node's task is created, so a wide fan-out never has more than
            # max_parallel_nodes node tasks alive. The spawner runs beside the drain below, which must keep resolving
            # dispatch barriers.
            node_semaphore = asyncio.Semaphore(self._max_parallel_nodes)
            tasks: list[asyncio.Task] = []

            stop = self._interrupt_event

            async def _run_node_bounded(nid: str) -> None:
                try:
                    if stop is not None:        # in the node's own task, so what it calls can stop itself
                        bind_call_scope(CallScope(parent=current_call_scope(), interrupt=stop))
                    # This node execution's identity, for the child runs it starts (its own task's context).
                    enter_node_run(self._node_run_key(nid, context.iteration))
                    await self._stream_node(nid, context, queue)
                finally:
                    node_semaphore.release()

            async def _spawn_nodes() -> None:
                for nid in ready_ordered:
                    await node_semaphore.acquire()
                    tasks.append(asyncio.create_task(_run_node_bounded(nid)))

            spawner = asyncio.create_task(_spawn_nodes())
            results: dict[str, _NodeDone] = {}
            done_count = 0
            stopped: _GraphStopped | None = None
            try:
                while done_count < len(ready_ordered):
                    item = await queue.get()
                    if isinstance(item, _ToolDispatchBarrier):
                        # Resolved the INSTANT this sentinel is dequeued, never yielded further: reaching this line for
                        # item N is only possible once item N-1's own `yield` below was resumed, which only happens
                        # after dispatch.py's translate_stream_event+append for item N-1 already ran to completion.
                        #
                        # A CHILD executor's events only reached its parent's queue by then: wait for the parent's
                        # drainer (and so on up) to have them written, then release the node.
                        if self._parent_dispatch_barrier is not None and not item.future.done():
                            await self._parent_dispatch_barrier()
                        if not item.future.done():
                            item.future.set_result(None)
                        continue
                    if isinstance(item, _NodeDone):
                        done_count += 1
                        if isinstance(item.error, _GraphStopped):
                            stopped = item.error        # the other nodes get the same Stop: let each end by itself
                            continue
                        if ends_the_turn(item.error):
                            raise item.error            # the node did not fail: the run goes on from its last saved state
                        results[item.node_id] = item
                        # Emit completed / failed for this node as soon as its _NodeDone lands. Skip emission for the
                        # suspended sentinel (the approval-yield path): the node is parked, not done; its real
                        # completion event lands on the resume-from-checkpoint path.
                        if item.suspended:
                            continue
                        # graph_transition EXIT for this node. status mirrors the _NodeDone outcome: 'failed' when an
                        # error is attached, 'completed' otherwise. Suspended nodes are skipped above so their exit
                        # lands on resume, not here.
                        yield _GraphTransitionEvent(  # type: ignore[misc]
                            node_id=item.node_id,
                            node_kind=self._node_kind_for(item.node_id),
                            phase="exit",
                            status="failed" if item.error is not None
                            else "completed",
                        )
                        w = self._node_turn_logs.get(item.node_id)
                        started_at = node_started_at.get(
                            item.node_id, datetime.now(timezone.utc),
                        )
                        if w is not None:
                            duration_ms = max(
                                0,
                                int((
                                    datetime.now(timezone.utc) - started_at
                                ).total_seconds() * 1000),
                            )
                            if item.error is None:
                                await _safe_graph_turn_log(
                                    w,
                                    TurnLogCompleted(
                                        seq=0,
                                        ts=datetime.now(timezone.utc),
                                        node_id=item.node_id,
                                        iteration=context.iteration,
                                        superstep_id=superstep_id,
                                        duration_ms=duration_ms,
                                    ),
                                )
                            else:
                                # Two shapes reach here: a real BaseException or a pre-stringified error (FanOut /
                                # template / End nodes). Route the former through to_problem_details so NetworkError ->
                                # 504, AuthenticationError -> 401, etc., land in the UI; keep the latter wrapped in a
                                # generic 500.
                                if isinstance(item.error, BaseException):
                                    error_envelope = to_problem_details(
                                        item.error,
                                    )
                                    if item.ended_detail and (
                                        error_envelope.extensions is not None
                                    ):
                                        error_envelope.extensions[
                                            "ended_detail"
                                        ] = item.ended_detail
                                else:
                                    error_envelope = ProblemDetails(
                                        type="/errors/graph-node-failed",
                                        title="Graph node failed",
                                        status=500,
                                        detail=redact_credentials(str(item.error)),
                                        extensions={
                                            "ended_detail": (
                                                item.ended_detail
                                            ),
                                        },
                                    )
                                await _safe_graph_turn_log(
                                    w,
                                    TurnLogFailed(
                                        seq=0,
                                        ts=datetime.now(timezone.utc),
                                        node_id=item.node_id,
                                        iteration=context.iteration,
                                        superstep_id=superstep_id,
                                        duration_ms=duration_ms,
                                        error=error_envelope,
                                    ),
                                )
                    else:
                        yield item
                if stopped is not None:
                    raise stopped       # the cut superstep contributes nothing
            finally:
                # Belt-and-braces: tasks should all have completed by now,
                # but if the caller closed the iterator early, cancel. The
                # spawner first: once cancelled it starts no further task.
                spawner.cancel()
                for t in (spawner, *tasks):
                    if not t.done():
                        t.cancel()
                for t in (spawner, *tasks):
                    try:
                        await t
                    except (asyncio.CancelledError, Exception):
                        # Swallow cancellation (we cancelled them) and any
                        # task-body error during cleanup, but let
                        # SystemExit / KeyboardInterrupt / GeneratorExit
                        # propagate so the process can shut down cleanly.
                        pass
                # Emit superstep_ended + close per-node writers.
                # Happens BEFORE the per-node results loop / termination
                # decisions so the graph-level log captures every
                # superstep even on a break that follows.
                completed_node_ids = sorted(
                    nid for nid, d in results.items()
                    if d.error is None and not d.suspended
                )
                failed_node_ids = sorted(
                    nid for nid, d in results.items()
                    if d.error is not None
                )
                await _safe_graph_turn_log(
                    self._graph_turn_log,
                    TurnLogSuperstepEnded(
                        seq=0,
                        ts=datetime.now(timezone.utc),
                        iteration=context.iteration,
                        superstep_id=superstep_id,
                        completed_node_ids=completed_node_ids,
                        failed_node_ids=failed_node_ids,
                        duration_ms=max(
                            0,
                            int((
                                datetime.now(timezone.utc) - ss_started_at
                            ).total_seconds() * 1000),
                        ),
                    ),
                )
                # Per-node writers stay open across supersteps -- they
                # are closed by _close_turn_logs() when the run ends.
                self._current_superstep_id = None

            # Apply per-node results to the supersteps' node_states + graph context, decide whether to terminate.
            #
            # End nodes no longer short-circuit the outer loop; they only emit their _GraphEndOutputEvent and produce a
            # NodeOutput. The loop terminates when the ready set drains naturally.
            any_failed = False
            # Error events to yield AFTER the per-node loop (yielding
            # inside the loop while we mutate node_states would be fine,
            # but emitting once we've classified everything keeps the
            # ordering predictable: results first, then the terminal error).
            error_events: list[_GraphErrorEvent] = []
            for nid in ready_ordered:
                done = results.get(nid)
                # A suspended ToolCall has already been recorded into ``_pending_toolcalls``; leave its status as
                # RUNNING (set above by the pre-run snapshot) and skip context updates. The post-superstep block detects
                # pending entries and propagates YieldToWorker.
                if done is not None and done.suspended:
                    continue
                if not self._apply_node_result(nid, done, context, node_states):
                    continue
                err_text = (
                    str(done.error) if done is not None else "no result"
                )
                any_failed = True
                # Persist that an un-suppressed failure occurred so it survives a park - any_failed and
                # ended_reason/ended_detail below are pure locals of THIS call to _run_superstep_loop, discarded if a
                # park raises before the `if any_failed:` check further down ever runs (the pending-park branch is
                # checked FIRST). Sticky: first un-suppressed failure wins, never overwritten by a later one - mirrors
                # ended_reason's own `if ended_reason is None:` pattern below.
                if self._pending_ended_reason is None:
                    self._pending_ended_reason = "failed"
                # When the failure carries an error code (e.g. End-node output validation), propagate it so the
                # executor's final state records both reason="failed" and the code, and emit a terminal _GraphErrorEvent
                # for taps to see.
                if done is not None and done.ended_detail is not None:
                    ended_reason = "failed"
                    ended_detail = done.ended_detail
                    if self._pending_ended_detail is None:
                        self._pending_ended_detail = done.ended_detail
                    error_events.append(
                        _GraphErrorEvent(
                            code=done.ended_detail,
                            message=err_text,
                            node_id=nid,
                        )
                    )

            # No commit here: the superstep's results are committed together with what they decide - the WAITING save of
            # a park, the terminal save of a failure, or the boundary save below once the next ready set is known - so a
            # resume never has to route a settled superstep again.

            # If any ToolCall(s) yielded for approval this superstep, save the checkpoint via the subclass hook + raise
            # YieldToWorker so the worker can park the session. The first pending entry's parked_event_key becomes the
            # wake-up key; subsequent entries are drained on the resume path. ``_save_state`` is called with
            # ``SessionStatus.WAITING`` so the persisted state reflects the paused world.
            if (
                self._pending_toolcalls
                or self._pending_agent_yields
                or self._pending_tool_waits
            ):
                # AG-H1: the nodes that settled beside the park keep their successors (and a FanOut its instances): folded into
                # self._ready_set now, so the checkpoint carries them. Not when an un-suppressed failure already dooms the run.
                if not any_failed:
                    routing_error = await self._fold_successors_before_park(
                        {nid for nid in ready_ordered if not (results.get(nid) is not None and results[nid].suspended)},
                        context,
                    )
                    if routing_error is not None:
                        yield routing_error  # type: ignore[misc]
                # NO self._ready_set reset here: the loop above has discarded every node that settled in THIS superstep,
                # and what is left is the parked entries and what is not folded in yet. A reset to ready_ordered would
                # dispatch the settled nodes again on a resume. Keep context and node_states up to date for the
                # snapshot.
                self._context = context
                self._node_states = node_states
                await self._save_state(
                    iteration=context.iteration,
                    node_states=node_states,
                    status=SessionStatus.WAITING,
                )
                # Park on the full pending set (tool_call approvals + agent-node yields + tool_wait batches). A
                # co-pending human gate always wins the choice below (_build_pending_park_exception); a tool_wait-only
                # mix parks as a flattened ToolWaitPark instead. Any one key firing wakes the session, which resumes
                # that node/batch and re-parks on the rest.
                raise self._build_pending_park_exception()

            if any_failed:
                # ended_reason / ended_detail may already be set by the per-node handler above (e.g. End-node failure
                # carries an error code); only fall back when nothing's been set.
                if ended_reason is None:
                    ended_reason = "failed"
                for ev in error_events:
                    yield ev  # type: ignore[misc]
                break

            # ``drain_then_fail``: once every instance for a (FanOut, target) pair has reported, if any failed terminate
            # the graph ``failed`` with ``fanin_upstream_failed``. We check every drain state because multiple FanOut
            # specs can target different ids; the first one that signals failure wins.
            drain_event = self._drain_then_fail_event()
            if drain_event is not None:
                yield drain_event  # type: ignore[misc]
                ended_reason = "failed"
                ended_detail = "fanin_upstream_failed"
                break

            # Compute next ready set by evaluating outgoing edges.
            try:
                next_ready = await self._compute_next_ready(
                    set(ready_ordered), context
                )
            except _RoutingFailed as exc:
                logger.warning(
                    "GraphExecutor: routing failed",
                    extra={
                        "graph_id": self._graph.id,
                        "node_id": exc.source_node_id,
                        "error": str(exc),
                    },
                )
                yield _GraphErrorEvent(  # type: ignore[misc]
                    code="routing_failed",
                    message=str(exc),
                    node_id=exc.source_node_id,
                )
                ended_reason = "failed"
                ended_detail = "routing_failed"
                break
            except Exception as exc:  # noqa: BLE001 -- ConfigError or a raising router: end failed, never leave the run RUNNING
                logger.warning(
                    "GraphExecutor: edge evaluation failed",
                    extra={"graph_id": self._graph.id, "error": str(exc)},
                )
                self._last_failure_text = f"edge evaluation failed: {exc}"
                ended_reason = "failed"
                break

            # Drain any pending fan-out plans into the next-ready set. Each synthesized instance becomes a node in the
            # next superstep; per-instance dispatch resolves the underlying target node and renders its template with
            # fanout_* in scope.
            next_ready |= self._drain_pending_fanout(context)

            # Additive, not a bare reset - union is the default pattern for every successor-fold site in this class.
            # This ONE site is the exception: self._ready_set IS provably empty here, not just "likely" - a bare
            # `self._ready_set = next_ready` would be exactly as correct as this union, by construction, not by
            # inference.
            self._ready_set |= next_ready
            context.iteration += 1
            if self._ready_set:
                # The superstep boundary commit: the settled results, their node turns, and what runs next (the ready
                # set at the iteration it runs at, the fan-out bookkeeping). A reclaim resumes from here without routing
                # again. A drained ready set ends the run: the terminal save below is its commit, and a crash before it
                # re-runs the last superstep (its End emits again and the run ends as usual).
                await self._save_state(
                    iteration=context.iteration,
                    node_states=node_states,
                    status=SessionStatus.RUNNING,
                )

        if ended_reason is None:
            ended_reason = "completed"

        # Expose the terminal outcome so a parent subgraph node can detect a
        # failed child: a node-execution failure ends the run "failed" without
        # yielding a terminal _GraphErrorEvent, so the event stream alone is
        # not enough to tell success from failure.
        self._last_ended_reason = ended_reason
        self._last_ended_detail = ended_detail

        await self._save_state(
            iteration=context.iteration,
            node_states=node_states,
            status=SessionStatus.ENDED,
            ended_reason=ended_reason,
            ended_detail=ended_detail,
        )

        # Close every per-node writer + the graph-level writer now that
        # the run has ended. A subsequent invoke() on the same executor
        # is not supported (graph executors are single-shot), so this
        # is safe to do here rather than in __aexit__-style cleanup.
        await self._close_turn_logs()

    @property
    def last_done_reason(self) -> str | None:
        """Terminal sentinel for the session dispatch, or None mid-run.

        The dispatch path consumes the streaming invoke() directly, so the outcome has to be readable off the executor
        itself. Reporting nothing here is how a failed graph ended its session 'completed': dispatch's default for an
        executor with no last_done_reason is a clean stop.
        """
        outcome = getattr(self, "_last_ended_reason", None)
        if outcome is None:
            return None
        return "graph_ended" if outcome == "completed" else "graph_failed"

    async def _close_turn_logs(self) -> None:
        """Close every node + graph-level turn-log writer. Idempotent."""
        for w in list(self._node_turn_logs.values()):
            try:
                await w.aclose()
            except Exception:  # noqa: BLE001
                logger.exception("turn_log aclose failed; continuing")
        self._node_turn_logs.clear()
        try:
            await self._graph_turn_log.aclose()
        except Exception:  # noqa: BLE001
            logger.exception("graph turn_log aclose failed; continuing")

    # ---- Stream-event wrapping -------------------------------------------

    @staticmethod
    def _wrap_event(
        event: StreamEvent,
        node_id: str,
        iteration: int,
    ) -> StreamEvent:
        return ExtendedEvent(
            extended=_GraphNodeEvent(
                node_id=node_id,
                iteration=iteration,
                inner_type=event.type,
                inner_payload=event.model_dump(mode="json"),
            )
        )


__all__ = ["_BaseGraphExecutor"]
