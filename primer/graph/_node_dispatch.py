"""Per-node dispatch mixin for the graph executor: resolve a (possibly fan-out) node id, run one node of any kind and
recurse into subgraph nodes.

Mixed into :class:`primer.graph.base._BaseGraphExecutor`, whose indices and mid-flight bookkeeping the methods read
(``_nodes_by_id``, ``_fanout_instances``, ``_pending_toolcalls``, ``_pending_agent_yields``) and whose sibling methods
they call (``_dispatch_toolcall``, ``_build_sub_executor``, ``_stream_agent_node``, ``_wrap_event``).
"""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import json
import re
import uuid
from typing import TYPE_CHECKING, Any

from primer.agent.invoke import count_invocation_depth
from primer.agent.loop import _PARK_STOPPED_REFUSAL
from primer.agent.parked_round import ParkedRound
from primer.agent.stoppable_call import run_under_stop
from primer.graph._node_identity import (
    current_graph_node_id,
    reset_current_graph_node_id,
    reset_current_toolcall,
    set_current_graph_node_id,
    set_current_toolcall,
)
from primer.graph._node_refs import (
    _FanoutDrainState,
    _FanoutInstance,
    _fanout_scope,
    _FanoutSourceInvalid,
    _GraphStopped,
    _GraphEndOutputEvent,
    _GraphErrorEvent,
    _GraphTransitionEvent,
    _NodeDone,
    _PendingAgentYield,
    _PendingToolCall,
    _PendingToolWait,
    _ToolDispatchBarrier,
    _map_toolcall_result,
    _materialise_begin_output,
    _render_end_output,
    _render_fanin_output,
    _resolve_fanout_spec,
    _resolve_toolcall_arguments,
    await_tool_dispatch_barrier,
)
from primer.common.bounded_template import off_loop
from primer.graph.template import InputTemplateError, render_input_template
from primer.model.chat import (
    ExtendedEvent,
    Message,
    StreamEvent,
    TextPart,
    ToolCallEnd,
    ToolCallStart,
    ToolResultPart,
    ToolTurnCapReached,
    TurnWallClockReached,
    TurnStreamFailure,
    _ExecutorToolResult,
)
from primer.model.except_ import ConfigError
from primer.model.graph import (
    FAILED_ENDED_REASONS,
    FanOutSpec,
    GraphContext,
    NodeOutput,
    _AgentNodeRef,
    _BeginNode,
    _EndNode,
    _FanInNode,
    _FanOutNode,
    _GraphNodeRef,
    _ToolCallNode,
)
from primer.model.yield_ import ToolWaitPark, YieldToWorker, wait_deadline

if TYPE_CHECKING:
    from primer.agent.tool_manager import ToolExecutionManager

#: A fan-out copy's node id is its node's id with its place in the fan-out after it (``worker[2]``).
_INSTANCE_SUFFIX = re.compile(r"\[\d+\]$")


class _SubgraphFailed(Exception):
    """A ``graph`` node's child graph ended ``failed``.

    Raised by ``_stream_subgraph_node`` so the parent node is FAILED, not a silent empty success; a fan-out spec's
    ``on_failure`` applies as to any node failure.
    """


class _NodeDispatchMixin:
    """Per-node-kind dispatch + subgraph recursion for `_BaseGraphExecutor`."""

    def _resolve_node_def(self, node_id: str):
        """The node definition of ``node_id``; a fan-out instance id (``worker[2]``) resolves to its target's."""
        instance = self._fanout_instances.get(node_id)
        if instance is not None:
            return self._nodes_by_id[instance.target_node_id]
        return self._nodes_by_id[node_id]

    async def tool_manager_for_node(self, node_id: str) -> ToolExecutionManager:
        """The manager node ``node_id`` makes its calls with, for a tool job. A job's executor holds no fan-out
        instances, so a copy's id (``<node>[n]``) is read as its node's.
        """
        node = self._nodes_by_id.get(node_id) or self._nodes_by_id[_INSTANCE_SUFFIX.sub("", node_id)]
        return await self._select_node_tool_manager(node, await self._agent_resolver(node.agent_id))

    def _node_kind_for(self, node_id: str) -> str:
        """The ``kind`` of the node ``node_id`` resolves to, for the ``graph_transition`` events; ``"unknown"`` if a
        node def lacks one.
        """
        try:
            node_def = self._resolve_node_def(node_id)
        except KeyError:
            return "unknown"
        return getattr(node_def, "kind", "unknown")

    def _toolcall_answer_event(
        self,
        node_id: str,
        context: GraphContext,
        call_id: str,
        result: ToolResultPart,
    ) -> StreamEvent:
        """The ``tool_result`` event of a ToolCall node's call: the tool's answer, errors included, under the call row's
        id.
        """
        return self._wrap_event(
            ExtendedEvent(
                extended=_ExecutorToolResult(
                    call_id=call_id, output=result.output, error=result.error, metadata=result.metadata,
                )
            ),
            node_id,
            context.iteration,
        )

    async def _answer_toolcall_row(
        self,
        queue: "asyncio.Queue[Any]",
        node_id: str,
        context: GraphContext,
        call_id: str,
        result: ToolResultPart,
    ) -> None:
        await queue.put(self._toolcall_answer_event(node_id, context, call_id, result))

    async def _stream_node(
        self,
        node_id: str,
        context: GraphContext,
        queue: "asyncio.Queue[StreamEvent | _NodeDone | _ToolDispatchBarrier]",
    ) -> None:
        """Run one node; push events live to ``queue``, then a _NodeDone.

        A fan-out instance (``worker[2]``) renders its input_template with ``fanout_index`` and ``fanout_item`` in
        scope.
        """
        instance = self._fanout_instances.get(node_id)
        try:
            node = self._resolve_node_def(node_id)
        except KeyError:
            # The graph was edited while parked and no longer has this ready node. Fail it: the superstep drain waits
            # for a _NodeDone per node.
            await queue.put(_NodeDone(
                node_id=node_id, output=None, error=f"node {node_id!r} no longer exists in the graph", ended_detail="topology_drift",
            ))
            return
        extra_scope = _fanout_scope(instance)
        try:
            if isinstance(node, _FanOutNode):
                # FanOut only dispatches: record its NodeOutput, resolve every spec into instances and stash the plan
                # for the superstep loop to drain into next_ready.
                fanout_self_output = NodeOutput(
                    text=json.dumps(
                        {"node_id": node.id, "specs": len(node.specs)}
                    ),
                    parsed=None,
                    history=[],
                    iteration=context.iteration,
                )
                try:
                    all_instances: list[_FanoutInstance] = []
                    # Track which spec each instance came from so the per-node result handler can look up
                    # ``on_failure``.
                    instance_specs: list[tuple[_FanoutInstance, FanOutSpec]] = []
                    for spec in node.specs:
                        spec_insts = _resolve_fanout_spec(
                            spec, context, fanout_self_output
                        )
                        all_instances.extend(spec_insts)
                        for inst in spec_insts:
                            instance_specs.append((inst, spec))
                except _FanoutSourceInvalid as exc:
                    await queue.put(
                        _NodeDone(
                            node_id=node.id,
                            output=None,
                            error=exc.reason,
                            ended_detail="fanout_source_invalid",
                        )
                    )
                    return
                # Record the FanOut's own NodeOutput so downstream conditional
                # edges from FanOut can read it.
                await queue.put(
                    _NodeDone(
                        node_id=node.id,
                        output=fanout_self_output,
                        error=None,
                    )
                )
                # Stash plan + per-target expected counts for FanIn ready-set.
                self._pending_fanout[node.id] = all_instances
                counts: dict[str, int] = {}
                for inst in all_instances:
                    counts[inst.target_node_id] = (
                        counts.get(inst.target_node_id, 0) + 1
                    )
                for tgt, n in counts.items():
                    self._fanout_target_expected_count[tgt] = max(
                        self._fanout_target_expected_count.get(tgt, 0), n
                    )
                for spec in node.specs:
                    if spec.kind == "map" and spec.target_node_id not in counts:
                        # A map over an empty list gives its target an empty aggregator and expected count 0;
                        # ``_compute_next_ready`` then walks the target's out-edges, so a later fan-in runs on the empty
                        # list.
                        context.nodes[spec.target_node_id] = []
                        self._fanout_target_expected_count[spec.target_node_id] = 0
                # Per-instance spec lookup and per-(FanOut, target) drain state, so the result handler can branch on
                # ``on_failure``. fail_fast specs are registered too, for a consistent lookup.
                for inst, spec in instance_specs:
                    self._instance_to_spec[inst.synthesized_id] = (
                        node.id, spec,
                    )
                # Build / refresh one drain-state entry per (fanout, target).
                # Key uses '__' separator since target ids are normal identifiers.
                spec_target_counts: dict[tuple[str, str], int] = {}
                spec_by_target: dict[tuple[str, str], FanOutSpec] = {}
                for inst, spec in instance_specs:
                    key = (node.id, inst.target_node_id)
                    spec_target_counts[key] = (
                        spec_target_counts.get(key, 0) + 1
                    )
                    # All instances of one (fanout, target) share one FanOutSpec by construction.
                    spec_by_target[key] = spec
                for (fanout_id, target_id), expected in spec_target_counts.items():
                    drain_key = f"{fanout_id}__{target_id}"
                    spec = spec_by_target[(fanout_id, target_id)]
                    self._fanout_drain_state[drain_key] = _FanoutDrainState(
                        on_failure=spec.on_failure,
                        fanout_node_id=fanout_id,
                        target_node_id=target_id,
                        expected_count=expected,
                    )
                return
            if isinstance(node, _FanInNode):
                # FanIn only shapes data; a failure posts a _NodeDone with ended_detail, so the run ends ``failed``.
                fres = await _render_fanin_output(node, context)
                if fres.error_code is not None:
                    await queue.put(
                        _NodeDone(
                            node_id=node_id,
                            output=None,
                            error=fres.error_message or fres.error_code,
                            ended_detail=fres.error_code,
                        )
                    )
                    return
                fan_out = NodeOutput(
                    text=fres.text,
                    parsed=fres.parsed,
                    history=[],
                    iteration=context.iteration,
                )
                await queue.put(
                    _NodeDone(node_id=node_id, output=fan_out, error=None)
                )
                return
            if isinstance(node, _EndNode):
                # End likewise: render, validate, and fail the run through ended_detail.
                res = await _render_end_output(node, context)
                if res.error_code is not None:
                    await queue.put(
                        _NodeDone(
                            node_id=node_id,
                            output=None,
                            error=res.error_message or res.error_code,
                            ended_detail=res.error_code,
                        )
                    )
                    return
                out = NodeOutput(
                    text=res.text,
                    parsed=res.parsed,
                    history=[],
                    iteration=context.iteration,
                )
                # An End-output event, appended to messages.jsonl as an ``assistant_token``; taps that do not care drop
                # it.
                await queue.put(
                    _GraphEndOutputEvent(  # type: ignore[arg-type]
                        text=res.text,
                        parsed=res.parsed,
                        end_node_id=node_id,
                    )
                )
                await queue.put(
                    _NodeDone(node_id=node_id, output=out, error=None)
                )
                return
            if isinstance(node, _ToolCallNode):
                # ToolCall fires through the executor's ``_dispatch_toolcall`` hook; an approval gate yields and is
                # deferred below.
                try:
                    args = await off_loop(
                        _resolve_toolcall_arguments, node, context, extra_scope=extra_scope
                    )
                except Exception as exc:  # noqa: BLE001 -- Jinja / JSON parse
                    await queue.put(
                        _NodeDone(
                            node_id=node_id,
                            output=None,
                            error=str(exc),
                            ended_detail="template_error",
                        )
                    )
                    return
                # The node's call is a transcript row, so a run its tool delegates to has a call to nest under: the row
                # is written, and drained (the barrier), before the tool runs under the same id.
                call_id = str(uuid.uuid4())
                await queue.put(self._wrap_event(ToolCallStart(id=call_id, name=node.tool_id, index=0), node_id, context.iteration))
                await queue.put(self._wrap_event(ToolCallEnd(id=call_id, arguments=args, index=0), node_id, context.iteration))
                if self._coalesce_state is not None:
                    await await_tool_dispatch_barrier(queue)
                call_token = set_current_toolcall(node_id, call_id)
                try:
                    result = await run_under_stop(lambda: self._dispatch_toolcall(node, args), name=node.tool_id)
                    if result is None:      # a Stop: the call is answered, the cut superstep contributes nothing
                        await self._answer_toolcall_row(
                            queue, node_id, context, call_id, ToolResultPart(id=call_id, output=_PARK_STOPPED_REFUSAL, error=True),
                        )
                        raise _GraphStopped
                except YieldToWorker as yld:
                    # The approval gate yielded: record a pending entry and post a suspended sentinel, leaving the node
                    # unresolved. The executor checkpoints after the superstep settles and re-raises; the worker parks
                    # and resumes via ``resume_from_checkpoint`` once approved.
                    self._pending_toolcalls.append(
                        _PendingToolCall(
                            node_id=node_id,
                            tool_call_id=yld.tool_call_id,
                            parked_event_key=yld.yielded.event_key,
                            arguments=args,
                            tool_name=yld.yielded.tool_name,
                            resume_metadata=dict(
                                yld.yielded.resume_metadata or {}
                            ),
                            row_call_id=call_id,
                            deadline=wait_deadline(yld.yielded.timeout),
                        )
                    )
                    await queue.put(
                        _NodeDone(
                            node_id=node_id,
                            output=None,
                            error=None,
                            ended_detail=None,
                            suspended=True,
                        )
                    )
                    return
                except Exception as exc:  # noqa: BLE001
                    await self._answer_toolcall_row(
                        queue, node_id, context, call_id, ToolResultPart(id=call_id, output=str(exc), error=True),
                    )
                    await queue.put(
                        _NodeDone(
                            node_id=node_id,
                            output=None,
                            error=str(exc),
                            ended_detail="tool_execution_failed",
                        )
                    )
                    return
                finally:
                    reset_current_toolcall(call_token)
                await self._answer_toolcall_row(queue, node_id, context, call_id, result)
                mapped = await _map_toolcall_result(
                    result, output_schema=node.output_schema
                )
                if mapped.error_code is not None:
                    await queue.put(
                        _NodeDone(
                            node_id=node_id,
                            output=None,
                            error=mapped.error_message or mapped.error_code,
                            ended_detail=mapped.error_code,
                        )
                    )
                    return
                tc_out = NodeOutput(
                    text=mapped.text,
                    parsed=mapped.parsed,
                    history=[],
                    iteration=context.iteration,
                )
                await queue.put(
                    _NodeDone(node_id=node_id, output=tc_out, error=None)
                )
                return
            if isinstance(node, _BeginNode):
                # Begin only shapes data: no LLM call, no events. The workspace executor widens initial_input to dict or
                # str.
                gi = context.initial_input
                if isinstance(gi, list):
                    output: NodeOutput | None = _materialise_begin_output(
                        graph_input=None, initial_messages=gi
                    )
                else:
                    output = _materialise_begin_output(
                        graph_input=gi, initial_messages=[]
                    )
            elif isinstance(node, _GraphNodeRef):
                # Publish the instance id (``worker[0]``) for this node's turn, so ``_wrap_event`` tags sub-events with
                # it and fan-out siblings do not collide on ``node.id``.
                token = set_current_graph_node_id(node_id)
                try:
                    # The child run counts as a nested invocation, as invoke_graph's does.
                    with count_invocation_depth():
                        output = await self._stream_subgraph_node(
                            node, context, queue, extra_scope=extra_scope
                        )
                finally:
                    reset_current_graph_node_id(token)
            elif isinstance(node, _AgentNodeRef):
                # As above: the approval event_key and ``_wrap_event`` read this, so siblings do not collide on node.id
                # or a repeated provider tool_call_id.
                token = set_current_graph_node_id(node_id)
                try:
                    output = await self._stream_agent_node(
                        node, context, queue, extra_scope=extra_scope
                    )
                finally:
                    reset_current_graph_node_id(token)
            else:  # pragma: no cover -- discriminated union exhausted
                raise ConfigError(
                    f"unknown node kind: {type(node).__name__}"
                )
            await queue.put(
                _NodeDone(node_id=node_id, output=output, error=None)
            )
        except YieldToWorker as yld:
            if isinstance(node, _AgentNodeRef):
                # Defer the agent node: record the pending yield and post a suspended sentinel, so the superstep leaves
                # it unresolved and the executor checkpoints and re-raises. A yield from INSIDE a nested invoke_agent
                # carries ``yld.frames`` (root first) with a deeper leaf in ``yld.yielded``; keep both for the resume's
                # continuation walk.
                from primer.worker.frames import frames_to_jsonable
                nested_frames = list(getattr(yld, "frames", None) or [])
                self._pending_agent_yields.append(
                    _PendingAgentYield(
                        node_id=node_id,
                        tool_call_id=yld.tool_call_id,
                        event_key=yld.yielded.event_key,
                        tool_name=yld.yielded.tool_name,
                        resume_metadata=dict(yld.yielded.resume_metadata or {}),
                        llm_messages=list(yld.llm_messages or []),
                        iteration=context.iteration,
                        frames=frames_to_jsonable(nested_frames) if nested_frames else [],
                        leaf=yld.yielded.to_jsonable() if nested_frames else None,
                        # The tool round the node's park left unfinished, as the node's batch stamped it.
                        **ParkedRound.of_park(yld).stored_fields(),
                        deadline=wait_deadline(yld.yielded.timeout),
                        # Compaction controls: the ctx__ edits the in-progress turn made before this park (_agent_node.py stamps them on the yield).
                        context_edits=list(getattr(yld, "context_edits", None) or []),
                    )
                )
                await queue.put(
                    _NodeDone(
                        node_id=node_id, output=None, error=None,
                        ended_detail=None, suspended=True,
                    )
                )
                return
            # Non-agent yield (e.g. from a subgraph node): preserve the
            # prior behaviour of recording it as a node error.
            await queue.put(
                _NodeDone(node_id=node_id, output=None, error=yld)
            )
        except ToolWaitPark as twp:
            # The graph sibling of the arm above. ToolWaitPark only comes from ``_stream_agent_node``'s
            # ``run_agent_turn`` and is NOT a YieldToWorker subclass: without this arm ``except BaseException`` below
            # records the batch as a node failure.
            if not isinstance(node, _AgentNodeRef):
                raise RuntimeError(
                    f"ToolWaitPark raised from a non-agent node {node_id!r} "
                    f"({type(node).__name__}) - structurally impossible, "
                    "tool_calls_as_claims only ever threads into agent-node "
                    "dispatch"
                ) from twp
            self._pending_tool_waits.append(
                _PendingToolWait(
                    node_id=node_id,
                    outstanding_task_ids=list(twp.outstanding_task_ids),
                    notifying_results=[
                        (scoped_id, result.model_dump(mode="json"))
                        for scoped_id, result in twp.notifying_results
                    ],
                    llm_messages=list(twp.llm_messages or []),
                    iteration=context.iteration,
                    call_ids=dict(twp.call_ids),
                    after=dict(twp.after),
                    repeatable=sorted(twp.repeatable),
                    # Compaction controls: same stamp as the YieldToWorker arm above (``_agent_node.py``).
                    context_edits=list(getattr(twp, "context_edits", None) or []),
                )
            )
            await queue.put(
                _NodeDone(
                    node_id=node_id, output=None, error=None,
                    ended_detail=None, suspended=True,
                )
            )
            return
        except BaseException as exc:
            # TurnStreamFailure is not a PrimerError: its code is read here by type, or it would be lost;
            # ``ended_detail_code`` is never None.
            await queue.put(
                _NodeDone(
                    node_id=node_id,
                    output=None,
                    error=exc,
                    ended_detail=(
                        exc.ended_detail_code
                        if isinstance(exc, (TurnStreamFailure, ToolTurnCapReached, TurnWallClockReached, InputTemplateError)) else None
                    ),
                )
            )
            if isinstance(exc, asyncio.CancelledError):
                raise

    async def _stream_subgraph_node(
        self,
        node: _GraphNodeRef,
        context: GraphContext,
        queue: "asyncio.Queue[StreamEvent | _NodeDone | _ToolDispatchBarrier]",
        *,
        extra_scope: dict[str, Any] | None = None,
    ) -> NodeOutput:
        """Recurse into a subgraph, forwarding events under the parent node id; ``extra_scope`` carries ``fanout_index``
        and ``fanout_item``.
        """
        if self._graph_resolver is None:
            raise ConfigError(
                f"subgraph node {node.id!r} requires a graph_resolver "
                "to be passed to the executor's constructor"
            )
        sub_graph = await self._graph_resolver(node.graph_id)
        # Fan-out instances of one subgraph node share node.id, so each gets its own child state subtree
        # (``<node>[i]``).
        instance_suffix = ""
        if extra_scope is not None:
            fanout_index = extra_scope.get("fanout_index")
            if fanout_index is not None:
                instance_suffix = f"[{fanout_index}]"
        sub_executor = await self._build_sub_executor(
            node, sub_graph, instance_suffix=instance_suffix
        )
        # The child's persisted state belongs to THIS execution of the node: a looping node runs its child again, a
        # reclaim of the same execution resumes it.
        sub_executor.bind_run_id(self._node_run_key(current_graph_node_id() or node.id, context.iteration))
        # The child's nodes await a barrier on the CHILD's queue, resolved once its events reached this queue; chain it
        # to a barrier here (after ITS parent's if this is a child too), so a delegated run still starts after its call
        # row is written.
        sub_executor.bind_parent_dispatch_barrier(
            functools.partial(await_tool_dispatch_barrier, queue)
        )

        rendered = await off_loop(
            render_input_template, node.input_template, context=context, extra_scope=extra_scope
        )
        sub_input = [Message(role="user", parts=[TextPart(text=rendered)])]

        # Forward every sub-event under THIS node's id, so taps see the parent graph's namespace, and collect text
        # deltas as a fallback NodeOutput. The runtime terminal events are plain dataclasses that would not survive
        # ``_wrap_event``: forward them as they are. Two carry the child's result; capture them, so streamed text never
        # shadows the canonical End output (as ``primer.graph.invoke_graph`` does).
        text_buf: list[str] = []
        end_output: _GraphEndOutputEvent | None = None
        sub_error: _GraphErrorEvent | None = None
        async for sub_event in sub_executor.invoke(sub_input):
            if isinstance(sub_event, _GraphEndOutputEvent):
                end_output = sub_event
                # Forwarded, but marked: the CHILD's result, not the run's (the session's final text is the top End's).
                await queue.put(dataclasses.replace(sub_event, nested=True))  # type: ignore[arg-type]
                continue
            if isinstance(sub_event, _GraphErrorEvent):
                if not sub_event.node_id:
                    # A child failure that names no node would read as the PARENT run's terminal in its log and close
                    # the outer window mid-run, so it takes this node's id (a failure inside the child keeps the
                    # innermost node's).
                    sub_event = dataclasses.replace(sub_event, node_id=current_graph_node_id() or node.id)
                sub_error = sub_event
                await queue.put(sub_event)  # type: ignore[arg-type]
                continue
            if isinstance(sub_event, _GraphTransitionEvent):
                # Node-lifecycle transitions are raw dataclasses that ``_wrap_event`` cannot read: forward them as they
                # are so the child's node ids reach the log and taps.
                await queue.put(sub_event)  # type: ignore[arg-type]
                continue
            # ``current_graph_node_id()`` is the instance-qualified id (``_stream_node`` sets it), so sibling subgraph
            # nodes forward under distinct tags; ``node.id`` when unset.
            await queue.put(
                self._wrap_event(
                    sub_event, current_graph_node_id() or node.id,
                    context.iteration,
                )
            )
            ev_type = getattr(sub_event, "type", None)
            if ev_type == "text-delta":
                delta = getattr(sub_event, "text", None)
                if delta:
                    text_buf.append(delta)

        # A failed child must fail the parent node, or the parent advances past a broken subgraph. It can fail with a
        # _GraphErrorEvent or with NO terminal event, so check its recorded outcome too. The raise makes a FAILED node
        # under the fan-out ``on_failure`` policy.
        child_ended = getattr(sub_executor, "_last_ended_reason", None)
        if sub_error is not None or child_ended in FAILED_ENDED_REASONS:
            detail = (
                sub_error.message
                if sub_error is not None
                else getattr(sub_executor, "_last_ended_detail", None)
                or "child graph ended failed"
            )
            raise _SubgraphFailed(
                f"subgraph {node.graph_id!r} (node {node.id!r}) failed: {detail}"
            )

        # The child's End output is the result; fall back to streamed text only when no end-output event came.
        if end_output is not None:
            return NodeOutput(
                text=end_output.text,
                parsed=end_output.parsed,
                history=[],
                iteration=context.iteration,
            )
        return NodeOutput(
            text="".join(text_buf),
            parsed=None,
            history=[],
            iteration=context.iteration,
        )
