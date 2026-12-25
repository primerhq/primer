"""Agent-node turn machinery mixin for the graph executor.

`_AgentNodeMixin` owns how an agent-backed graph node runs a turn and how
a parked agent node resumes:

* ``_select_node_tool_manager`` — pick (or suppress) tools for the node;
* ``_agent_node_output`` — shape a NodeOutput from the produced messages;
* ``_stream_agent_node`` — run one agent turn, streaming events, capturing
  a yielding-tool park onto the YieldToWorker for the resume path;
* ``_resume_agent_node`` — rebuild and continue a parked node's turn with
  the human's tool result injected.

It is a mixin: the methods read the executor's resolvers / principal /
context (``_agent_resolver``, ``_llm_resolver``, ``_tool_manager_resolver``,
``_principal``, ``_context``) and call sibling methods that remain on
``_BaseGraphExecutor`` (``_load_node_history``, ``_persist_node_turn``,
``_resolve_node_def``, ``_wrap_event``). All are provided by the concrete
executor via the MRO.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from primer.agent.context_edits import AnchoredMessage, HistoryEdit, edit_to_dict
from primer.agent.context_tools import CTX_TOOLS
from primer.agent.loop import run_agent_turn
from primer.agent.parked_round import ParkedRound, finish_round
from primer.agent.prompt_render import render_system_prompt_or_raw
from primer.agent.soft_compaction import anchor_stream, build_soft_turn
from primer.agent.tool_manager import ToolExecutionManager
from primer.common.log import redact_credentials
from primer.graph._node_identity import current_graph_node_id
from primer.graph._node_refs import (
    _fanout_scope,
    _NodeDone,
    _PendingAgentYield,
    _ToolDispatchBarrier,
    await_tool_dispatch_barrier,
)
from primer.common.bounded_template import off_loop
from primer.graph.template import render_input_template
from primer.model.chat import Message, StreamEvent, TextPart, ToolResultPart, ToolTurnCapReached, TurnWallClockReached
from primer.model.graph import GraphContext, NodeOutput, _AgentNodeRef
from primer.model.principal import PrincipalRef
from primer.model.yield_ import ToolWaitPark, YieldToWorker


if TYPE_CHECKING:
    from collections.abc import Callable

    from primer.model.agent import Agent
    from primer.session.persistence import _CoalesceState


logger = logging.getLogger(__name__)

#: A fan-out copy's node id is its node's id with its place in the fan-out after it (``worker[2]``).
_INSTANCE_SUFFIX = re.compile(r"\[\d+\]$")


def _make_node_scoped_call_resolver(
    coalesce_state: "_CoalesceState", node_id: str,
) -> "Callable[[str], tuple[str, int]]":
    """Build the NODE-QUALIFIED resolver a graph node's tool-dispatch seam
    uses to turn a raw provider tool-call id into ``(scoped_id, record_seq)``.

    Graph-surface sibling of ``primer.session.dispatch._make_scoped_call_
    resolver``: SAME two-step lookup (``scoped_call_ids`` then
    ``tool_call_record_seq``), but keyed ``(node_id, raw_id)`` instead of
    ``(None, raw_id)`` -- concurrent fan-out siblings of the SAME base node
    reuse raw provider ids, so ``node_id`` (already the fan-out-instance-
    qualified id, e.g. ``"worker[0]"`` -- see ``current_graph_node_id``)
    disambiguates them exactly like every other per-node lookup on this
    surface (tool_names, scoped_call_ids itself). A PURE lookup, same as
    the chat/workspace version -- the graph surface's own ordering concern
    (the live fan-out queue race) is handled separately by
    ``await_dispatch_barrier``, never folded in here (01a0518b review
    ruling on fork (b)). Built FRESH at every dispatch call, never cached
    across turns or nodes -- ``coalesce_state`` is re-bound each turn and
    a node's own identity can change between dispatches (fan-out).
    """
    def _resolve(raw_call_id: str) -> tuple[str, int]:
        scoped_id = coalesce_state.scoped_call_ids.get((node_id, raw_call_id))
        if scoped_id is None:
            raise RuntimeError(
                f"resolve_scoped_call: no scoped id for node {node_id!r} "
                f"raw tool-call id {raw_call_id!r} - ToolCallStart never "
                "minted one this turn"
            )
        record_seq = coalesce_state.tool_call_record_seq.get(scoped_id)
        if record_seq is None:
            raise RuntimeError(
                f"resolve_scoped_call: scoped id {scoped_id!r} (node "
                f"{node_id!r}) has no durable TOOL_CALL record_seq yet - "
                "the durable-append-before-claimable invariant broke"
            )
        return scoped_id, record_seq
    return _resolve


def _parked_round_of(pending: Any) -> ParkedRound:
    """The tool round a pending entry carries (ticket 01a15327). ``getattr``: ``_resume_agent_node`` is also handed a ``_PendingToolWait`` (a claims batch is
    answered whole, so it has no round to finish)."""
    return ParkedRound.from_record(getattr(pending, "completed_results", None), getattr(pending, "remaining_calls", None))


def _carried_scoped_ids(pending: Any, park: YieldToWorker) -> dict[str, str]:
    """The scoped ids of the round's calls that still wait after ``park``, a pause in the SAME round the entry ``pending`` carries (ticket 01a15327).

    The entry's own ``remaining_scoped_call_ids``, kept for the calls ``park`` still names. The node's re-park carries them, instead of relying on the
    resume drain's stash, which runs only when the drain has a tap. A damaged map (not a dict) carries nothing.
    """
    known = getattr(pending, "remaining_scoped_call_ids", None)
    if not isinstance(known, dict):
        return {}
    return {call.id: known[call.id] for call in park.remaining_calls or [] if call.id in known}


def _strip_json_fences(text: str) -> str:
    """Strip a single wrapping markdown code fence from ``text``.

    Local models habitually wrap structured output in `````json ... ``````
    fences even when a ``response_format`` JSON schema is requested -- backends
    like LM Studio / llama.cpp treat the schema as a soft hint, not constrained
    decoding, so the fence survives. A plain ``json.loads`` then fails and the
    node's ``parsed`` is silently lost, which breaks any ``json_path`` router
    gating on a parsed field (the gate sees nothing and falls through to its
    default branch -- e.g. a loop that never converges). Tolerate the common
    fence shapes so the gate still sees the structured verdict. A string with
    no leading fence is returned unchanged (only surrounding whitespace
    trimmed), so raw-JSON output is unaffected.
    """
    s = text.strip()
    if s.startswith("```"):
        newline = s.find("\n")
        if newline != -1:
            s = s[newline + 1:]  # drop the opening ``` / ```json line
        if s.rstrip().endswith("```"):
            s = s.rstrip()[:-3]  # drop the closing fence
    return s.strip()


class _AgentNodeMixin:
    """Agent-node turn + resume methods for `_BaseGraphExecutor`."""

    async def _resolve_node_llm(self, node: _AgentNodeRef, agent):
        """Resolve the adapter + model for one node, honouring its override.

        The second argument is passed ONLY when the node declares one. The
        resolver is caller-supplied and the overwhelming majority take a
        single ``agent``; calling those with two arguments would break every
        graph that never wanted an override in the first place.
        """
        if node.profile_id:
            return await self._llm_resolver(agent, node.profile_id)
        return await self._llm_resolver(agent)

    async def tool_manager_for_node(self, node_id: str) -> ToolExecutionManager:
        """The manager node ``node_id`` makes its calls with, for a tool job; a fan-out copy's id is ``<node>[n]``."""
        node = self._nodes_by_id.get(node_id) or self._nodes_by_id[_INSTANCE_SUFFIX.sub("", node_id)]
        return await self._select_node_tool_manager(node, await self._agent_resolver(node.agent_id))

    async def _select_node_tool_manager(
        self, node: _AgentNodeRef, agent: "Agent",
    ) -> ToolExecutionManager:
        """Pick the tool manager for an agent node. A structured-output
        node (``response_format`` set) is offered NO tools: the workspace
        holder auto-injects tools into every node, and grammar-based
        providers (LM Studio / llama.cpp / Ollama) reject a forced
        json_schema combined with tools ("cannot combine structured
        output constraints with lazy grammar"). Otherwise use the
        resolver, else an empty manager.
        """
        # These two fallbacks carry NO toolset providers, so the RBAC tool
        # floor is unreachable through them; still pass the system principal
        # (never None) to honour the invariant that every manager resolves
        # to a real invoker and to stay safe if tools are ever added here.
        if node.response_format is not None:
            return ToolExecutionManager(
                initiated_by=PrincipalRef.system(), turn_no=self._turn_no,
            )
        if self._tool_manager_resolver is not None:
            return await self._tool_manager_resolver(agent)
        return ToolExecutionManager(
            initiated_by=PrincipalRef.system(), turn_no=self._turn_no,
        )

    def _agent_node_output(
        self,
        produced_messages: list[Message],
        response_format: dict[str, Any] | None,
        history: list[Message],
        iteration: int,
    ) -> NodeOutput:
        """Build a NodeOutput from an agent turn's produced messages: the
        last assistant message's text, plus ``parsed`` (JSON) when the node
        had a ``response_format``.

        ``parsed`` is the most recent assistant message (scanning from the
        end) whose text parses as the schema's JSON, not necessarily the
        LAST assistant message (X3.5): a round that also carried a real tool
        call streams its structured answer as text (the adapter's
        ``structured_output`` emulation), the turn continues, and a later
        plain-text answer would otherwise win the output and drop the
        structured answer.
        """
        last_assistant: Message | None = None
        for msg in reversed(produced_messages):
            if msg.role == "assistant":
                last_assistant = msg
                break
        text = ""
        if last_assistant is not None:
            text = "".join(
                p.text  # type: ignore[union-attr]
                for p in last_assistant.parts
                if p.type == "text"
            )
        parsed: dict[str, Any] | None = None
        if response_format is not None:
            for msg in reversed(produced_messages):
                if msg.role != "assistant":
                    continue
                candidate = "".join(
                    p.text  # type: ignore[union-attr]
                    for p in msg.parts
                    if p.type == "text"
                )
                if not candidate:
                    continue
                try:
                    loaded = json.loads(_strip_json_fences(candidate))
                except json.JSONDecodeError:
                    continue
                parsed = loaded if isinstance(loaded, dict) else {"value": loaded}
                break
        return NodeOutput(
            text=text, parsed=parsed, history=history, iteration=iteration,
        )

    async def _stream_agent_node(
        self,
        node: _AgentNodeRef,
        context: GraphContext,
        queue: "asyncio.Queue[StreamEvent | _NodeDone | _ToolDispatchBarrier]",
        *,
        extra_scope: dict[str, Any] | None = None,
    ) -> NodeOutput:
        """Run one agent-backed node; identical semantics to a standalone agent.

        ``extra_scope`` carries per-fan-out-instance vars (``fanout_index``,
        ``fanout_item``) for synthesized invocations (Spec B §2.1).
        """
        agent = await self._agent_resolver(node.agent_id)
        llm, llm_model = await self._resolve_node_llm(node, agent)
        tool_manager = await self._select_node_tool_manager(node, agent)

        # Render the input template -> single user-role Message.
        rendered = await off_loop(
            render_input_template, node.input_template, context=context, extra_scope=extra_scope
        )
        new_user_msg = Message(role="user", parts=[TextPart(text=rendered)])

        # 01a05935 item 3: instance-qualified, same reasoning as the
        # event-tagging line below - concurrent fan-out siblings of this
        # SAME agent node must not read/write the SAME history rows.
        # Both storage backends key purely on whatever string they're
        # given, so this is the complete fix (no storage-layer change).
        history_node_id = current_graph_node_id() or node.id

        # Build the prompt: system + history + new user msg.
        history = await self._load_node_history(history_node_id)
        prompt: list[Message] = []
        if agent.system_prompt:
            sys_text = render_system_prompt_or_raw(agent.system_prompt, context.ctx)
            prompt.append(
                Message(role="system", parts=[TextPart(text=sys_text)])
            )
        prompt.extend(history)
        prompt.append(new_user_msg)

        # 01a0518b (graph-surface boundary d): built FRESH for this
        # dispatch, never cached - history_node_id is THIS call's fan-out-
        # instance-qualified identity (same value the event-tagging line
        # below uses), and coalesce_state is re-bound every turn. None
        # when the executor never opted in (bind_coalesce_state was never
        # called), which keeps _dispatch_tool_calls's own gate a no-op -
        # byte-identical to today's in-process behaviour.
        resolve_scoped_call = None
        await_dispatch_barrier = None
        if self._coalesce_state is not None:
            resolve_scoped_call = _make_node_scoped_call_resolver(
                self._coalesce_state, history_node_id,
            )
            # Live fan-out: this node's own queue.put() calls above race
            # the drainer, unlike a pull-chain - see await_tool_dispatch_
            # barrier's own docstring.
            await_dispatch_barrier = functools.partial(
                await_tool_dispatch_barrier, queue,
            )

        # Compaction controls (task 5): an agent with soft_compaction on runs
        # its node turns with the soft layer installed - the two ctx__ tools
        # on the call, the anchored history, the note WITHOUT the
        # automatic-compaction sentence (a node has no hard trigger) - and the
        # turn's edits persist with the turn's messages (or ride the park).
        # Structured-output nodes get NO tools at all (grammar providers refuse
        # tools + json_schema), so they stay byte-identical to today.
        turn_tools = None
        soft_budget = None
        turn_edits: list[HistoryEdit] = []
        stored_edits: list[dict[str, Any]] = []
        if agent.soft_compaction is not None and node.response_format is None:
            stored_edits = await self._load_node_context_edits(history_node_id)
            turn_tools = [
                *await tool_manager.list_tools(principal=self._principal),
                *CTX_TOOLS,
            ]
            session = getattr(self, "_workspace_session", None)
            soft_budget, guard, turn_edits = build_soft_turn(
                agent=agent,
                llm_model=llm_model,
                system_count=1 if agent.system_prompt else 0,
                anchored=[
                    AnchoredMessage(a, m)
                    for a, m in zip(anchor_stream(history, stored_edits), history)
                ],
                stored_edits=stored_edits,
                tools=turn_tools,
                recorder=tool_manager.event_recorder,
                session_id=getattr(session, "session_id", None),
                workspace_id=getattr(session, "workspace_id", None),
            )
            tool_manager.context_edit_handler = guard

        # Delegate to the shared agent loop. Tool dispatch (multi-turn
        # if the LLM emits ToolCallParts) happens transparently here --
        # graph nodes get the same behaviour as standalone agents.
        produced_messages: list[Message] = []
        capped: list[bool] = []
        wall_capped: list[bool] = []
        try:
            async for event in run_agent_turn(
                agent=agent,
                llm=llm,
                llm_model=llm_model,
                tool_manager=tool_manager,
                prompt=prompt,
                response_format=node.response_format,
                principal=self._principal,
                messages_out=produced_messages,
                capped_out=capped,
                wall_capped_out=wall_capped,
                artifact_storage=self._artifact_storage,
                turn_no=self._turn_no,
                # 01a0518b boundary (d): the graph-side ToolWaitPark
                # park-write path now exists - _node_dispatch.py's own
                # `except ToolWaitPark` arm catches whatever this raises
                # (the former SAFETY GAP: a hardcoded False here, since
                # nothing caught it yet and a stray park would have fallen
                # into that dispatch loop's `except BaseException`
                # catch-all as a silent node failure).
                tool_calls_as_claims_enabled=self._tool_calls_as_claims_enabled,
                resolve_scoped_call=resolve_scoped_call,
                await_dispatch_barrier=await_dispatch_barrier,
                tools=turn_tools,
                budget=soft_budget,
            ):
                # 01a0518f: current_graph_node_id() is the fan-out-
                # instance-qualified id (_stream_node sets it before
                # calling in), so concurrent siblings of this SAME agent
                # node tag their streamed events distinctly instead of
                # colliding on the shared base node.id - see
                # primer.graph._node_identity. Falls back to node.id when
                # unset (byte-identical to before that call path).
                await queue.put(
                    self._wrap_event(
                        event, current_graph_node_id() or node.id,
                        context.iteration,
                    )
                )
        except YieldToWorker as yld:
            # A yielding tool (ask_user) or an approval gate fired. The
            # standalone agent executor stamps the in-progress assistant
            # turn onto the exception; graph nodes call run_agent_turn
            # directly, so do it here so the resume path can rehydrate it.
            if not yld.llm_messages:
                yld.llm_messages = [
                    m.model_dump(mode="json") for m in produced_messages
                ]
            # Compaction controls: the turn's own edits (not the stored ones -
            # those are already persisted) ride the park, since the turn's
            # messages do; the resume rebuilds the guard with them.
            new_edits = turn_edits[len(stored_edits):]
            if new_edits and not getattr(yld, "context_edits", None):
                yld.context_edits = [edit_to_dict(e) for e in new_edits]
            raise
        except ToolWaitPark as exc:
            # 01a0518b boundary (d): same stamp, same reasoning, as the
            # YieldToWorker arm above - ToolWaitPark is deliberately NOT a
            # YieldToWorker subclass (see its own docstring), so it needs
            # its own explicit arm here too, mirroring
            # _BaseAgentExecutor's identical stamp for the chat/workspace
            # surface (primer/agent/base.py). _dispatch_as_claims leaves
            # llm_messages unset at raise time by contract - without this,
            # a graph-live-dispatch tool_wait park would silently lose the
            # in-progress assistant tool_use message the resume path needs
            # to reconstruct [assistant_tool_use, tool_result] history.
            if not exc.llm_messages:
                exc.llm_messages = [
                    m.model_dump(mode="json") for m in produced_messages
                ]
            # Compaction controls: same stamp as the YieldToWorker arm above.
            new_edits = turn_edits[len(stored_edits):]
            if new_edits and not getattr(exc, "context_edits", None):
                exc.context_edits = [edit_to_dict(e) for e in new_edits]
            raise

        # Persist the new user msg + every message produced this turn
        # (assistant + any tool result messages from the loop).
        all_new = [new_user_msg] + produced_messages
        new_edits = turn_edits[len(stored_edits):]
        await self._persist_node_turn(
            history_node_id, context.iteration, all_new,
            context_edits=[edit_to_dict(e) for e in turn_edits] if new_edits else None,
        )

        if wall_capped:
            # The turn stopped at the agent's max_turn_seconds between rounds: the node did not
            # finish, and a node that did not finish is not a success (the same rule as the cap).
            raise TurnWallClockReached.after(
                agent_id=agent.id, max_turn_seconds=agent.max_turn_seconds, produced=produced_messages,
                subject=f"agent node {node.id!r}",
            )

        if capped:
            # The turn stopped at the agent's max_tool_turns: every call of the capped round was answered with an
            # error result (and persisted above, so the node's history stays valid) but the node did not finish. A
            # node that did not finish is not a success (the same rule as a failed tool or child graph).
            raise ToolTurnCapReached.after(
                agent_id=agent.id, max_tool_turns=agent.max_tool_turns, produced=produced_messages,
                subject=f"agent node {node.id!r}",
            )

        return self._agent_node_output(
            produced_messages, node.response_format,
            history + all_new, context.iteration,
        )

    async def _answer_parked_approval(
        self, pending: "_PendingAgentYield", tool_manager: ToolExecutionManager, decision: Any,
    ) -> ToolResultPart:
        """The tool result of the node's own parked approval gate, as the agent session gives it.

        ``decision`` is the payload the person's decision arrived as (``{"decision": "approved" | "rejected", ...}``, a ``YieldTimeout``, a ``YieldCancelled``;
        anything else, ``None`` included, is a rejection). It is applied by the helper the agent session resumes its own gate with
        (:func:`primer.worker.yield_runtime._resume_tool_approval`), with THIS node's manager and the executor's principal string, so a graph gate has no rules
        of its own:

        * approved: the gated call runs (``bypass_approval``) with the context of the resumed node (its session, the run's identity, the principal string a first
          dispatch would have been given), and the real result is the answer. A park made by ``system__call_tool`` runs its inner tool through
          :func:`primer.agent.inner_dispatch.dispatch_inner_tool`, with the inner tool's role checked again and a principal stored with the park never read;
        * anything else: nothing runs, and the answer is the error result that says the call was rejected (timed out, cancelled);
        * a tool that pauses again (``YieldToWorker``) is not an error: it leaves, stamped with this node's in-progress turn (the assistant message that made the
          call, so the next resume pairs the tool's own answer with it) and with the round the call waits in, unchanged (ticket 01a15327), and the resume loop
          parks the node again on the tool's own event;
        * any other failure of the call is an error result the node continues from, as the agent session's resume treats it, and is logged.
        """
        # Function-local: primer.worker.frames imports primer.graph at module level, so primer.worker is imported from here when the call is made.
        from primer.worker.yield_runtime import _resume_tool_approval

        try:
            answer = await _resume_tool_approval(
                blob={"yielded": {"resume_metadata": dict(pending.resume_metadata)}},
                payload=decision,
                tool_manager=tool_manager,
                principal=self._principal,
            )
        except (YieldToWorker, ToolWaitPark) as paused:
            if not paused.llm_messages:
                paused.llm_messages = list(pending.llm_messages)
            if isinstance(paused, YieldToWorker):
                # The same call of the round still waits: its round is the entry's (a nested run inside the approved call may have stamped its own).
                _parked_round_of(pending).stamp(paused)
                paused.remaining_scoped_call_ids = _carried_scoped_ids(pending, paused)
            raise
        except Exception as exc:  # noqa: BLE001 - fail-closed synthesis, as the agent session's resume does
            logger.exception("resume: the approved call of node %r (tool call %r) raised; answering it with an error result", pending.node_id, pending.tool_call_id)
            original = (pending.resume_metadata or {}).get("original_call") or {}
            answer = ToolResultPart(
                id=pending.tool_call_id,
                output=json.dumps({
                    "is_error": True,
                    "reason": f"approval resume failed: {type(exc).__name__}: {redact_credentials(str(exc))}",
                    "tool_name": original.get("name", "unknown"),
                }),
                error=True,
            )
        # The answer is to the call the entry waits on, which the model made and the prompt holds as a tool_use; the id the helper reads is the park's own record of that call (``original_call``).
        return answer if answer.id == pending.tool_call_id else answer.model_copy(update={"id": pending.tool_call_id})

    async def _resume_agent_node(
        self,
        pending: "_PendingAgentYield",
        tool_result_msg: Message | None,
        out_holder: dict,
        *,
        decision: Any = None,
    ) -> AsyncIterator[StreamEvent]:
        """Continue a parked agent node's turn with the injected tool result.

        Rebuilds the prompt from: system + persisted node history +
        re-rendered input_template (deterministic against the restored
        context) + the rehydrated in-progress assistant turn + the
        ``tool_result_msg`` (the human's ask_user answer / approval
        verdict), then continues ``run_agent_turn`` to completion.

        ``tool_result_msg`` is ``None`` when the caller delivers no answer. For the node's OWN approval gate that is the normal case: the decision is in
        ``decision`` and is applied here (:meth:`_answer_parked_approval`), because the approved call must run with THIS node's manager. The answer
        is yielded as the ``tool_result`` event of the call, so the drain records it under the call's row, before the continued turn. A tool that pauses
        again leaves as the ``YieldToWorker`` it raised and the node is parked again (nothing is answered or persisted). Any other entry with no answer is
        given an empty result, as it always was.

        01a06933: an async GENERATOR, not an awaited coroutine — forwards
        every event the continued ``run_agent_turn`` call produces
        (``_wrap_event``-tagged with ``pending.node_id``, the SAME node-
        tagging the live ``_stream_agent_node`` path's own queue-forwarding
        applies) instead of discarding them. Before this fix, a resumed
        node's OWN continuing turn — e.g. an ask_user answer triggering
        more tool calls before the node finishes — never reached
        ``resume_from_checkpoint``'s generator at all (an awaited call
        can't yield through its caller), so 01a0690a's resume-drain tap
        had nothing to see: those tool calls vanished from the durable
        record even after that fix landed.

        An async generator's own ``return`` cannot carry a value back to
        the caller the way a coroutine's can, so the final ``NodeOutput``
        goes into ``out_holder["output"]`` instead, set once the generator
        is fully drained — mirrors ``run_agent_turn``'s own
        ``messages_out`` out-parameter idiom (a caller-owned mutable
        container the callee fills as a side effect) rather than
        inventing a second convention for the same problem.
        """
        node = self._resolve_node_def(pending.node_id)
        assert isinstance(node, _AgentNodeRef)
        context = self._context
        assert context is not None
        agent = await self._agent_resolver(node.agent_id)
        llm, llm_model = await self._resolve_node_llm(node, agent)
        tool_manager = await self._select_node_tool_manager(node, agent)

        if tool_result_msg is None:
            if pending.is_own_approval_gate:
                answer = await self._answer_parked_approval(pending, tool_manager, decision)
                yield self._toolcall_answer_event(pending.node_id, context, answer.id, answer)
                tool_result_msg = Message(role="tool", parts=[answer])
            else:
                tool_result_msg = Message(role="tool", parts=[ToolResultPart(id=pending.tool_call_id, output="")])

        # Ticket 01a15327: the park may have left the node's tool round unfinished (its model asked for several calls in one round). The calls after the
        # parked one run now, in order, with the node's own manager (each meets its own role floor and approval gate), and their events are forwarded so
        # the drain records them under their call rows. The model is then sent ONE tool message answering every call of the round, once and in order. A
        # later call that asks to wait leaves with this turn and the round as it now stands, and the resume loop parks the node again on it. An entry
        # with no round (its call was the only one, or written before rounds were carried) is answered as before.
        parked_round = _parked_round_of(pending)
        if not parked_round.is_empty:
            answers: list[ToolResultPart] = []
            try:
                async for event in finish_round(
                    parked_round,
                    [part for part in tool_result_msg.parts if isinstance(part, ToolResultPart)],
                    tool_manager=tool_manager,
                    principal=self._principal,
                    results_out=answers,
                ):
                    yield self._wrap_event(event, pending.node_id, pending.iteration)
            except YieldToWorker as paused:
                if not paused.llm_messages:
                    paused.llm_messages = list(pending.llm_messages)
                paused.remaining_scoped_call_ids = _carried_scoped_ids(pending, paused)
                raise
            tool_result_msg = Message(role="tool", parts=answers)

        # The same scope the first dispatch rendered with (``_stream_node``): a parked fan-out
        # instance's template uses fanout_index / fanout_item, and the checkpoint restores the
        # instance (``_fanout_instances``) before this runs. Passing none made the render fail
        # on the undefined name, or quietly gave the model a different prompt.
        rendered = await off_loop(
            render_input_template, node.input_template, context=context,
            extra_scope=_fanout_scope(self._fanout_instances.get(pending.node_id)),
        )
        new_user_msg = Message(role="user", parts=[TextPart(text=rendered)])
        # 01a05935 item 3: pending.node_id is the fan-out-instance-
        # qualified id this specific park record belongs to (node.id
        # above is the base node's DEFINITION - _resolve_node_def
        # already collapsed the instance id to look it up), so it's the
        # authoritative key here, not a contextvar lookup - this method
        # isn't necessarily called from the same dispatch path that sets
        # current_graph_node_id, and pending.node_id is already exactly
        # right without depending on that ambient state being set.
        history = await self._load_node_history(pending.node_id)
        prompt: list[Message] = []
        if agent.system_prompt:
            sys_text = render_system_prompt_or_raw(agent.system_prompt, context.ctx)
            prompt.append(Message(role="system", parts=[TextPart(text=sys_text)]))
        prompt.extend(history)
        prompt.append(new_user_msg)
        rehydrated_assistant = [
            Message.model_validate(m) for m in pending.llm_messages
        ]
        # The node's own user message has ONE source: the input_template
        # re-rendered just above. A parked stamp (pending.llm_messages) is the
        # in-progress turn WITHOUT it, which is also what the first park in
        # _stream_agent_node stamps. The re-park arms below used to stamp
        # ``[new_user_msg, ...]``, so every resume after a second park prepended
        # the user input on top of a stamp that already began with it (and
        # persisted both). They no longer do, but a checkpoint written by that
        # code can still be parked: no produced or tool message has the user
        # role, so a leading user message in a stamp can only be that stale copy.
        # Drop it (a record re-parked N times carries N of them).
        while rehydrated_assistant and rehydrated_assistant[0].role == "user":
            rehydrated_assistant.pop(0)
        prompt.extend(rehydrated_assistant)
        prompt.append(tool_result_msg)

        # Compaction controls (task 5): the resumed turn's soft layer. Its
        # stored edits are the node's persisted ones PLUS the prior park's
        # (pending.context_edits: made by the earlier, never-finished turn, so
        # not persisted yet). The anchored region is the PERSISTED prefix only
        # - the rehydrated prefix and the injected tool result are this
        # turn's not-yet-written messages (no anchors), exactly as in the
        # first dispatch.
        turn_tools = None
        soft_budget = None
        turn_edits: list[HistoryEdit] = []
        stored_edits: list[dict[str, Any]] = []
        parked_edits: list[dict[str, Any]] = []
        if agent.soft_compaction is not None and node.response_format is None:
            parked_edits = list(getattr(pending, "context_edits", None) or [])
            stored_edits = [
                *await self._load_node_context_edits(pending.node_id),
                *parked_edits,
            ]
            turn_tools = [
                *await tool_manager.list_tools(principal=self._principal),
                *CTX_TOOLS,
            ]
            session = getattr(self, "_workspace_session", None)
            soft_budget, guard, turn_edits = build_soft_turn(
                agent=agent,
                llm_model=llm_model,
                system_count=1 if agent.system_prompt else 0,
                anchored=[
                    AnchoredMessage(a, m)
                    for a, m in zip(anchor_stream(history, stored_edits), history)
                ],
                stored_edits=stored_edits,
                tools=turn_tools,
                recorder=tool_manager.event_recorder,
                session_id=getattr(session, "session_id", None),
                workspace_id=getattr(session, "workspace_id", None),
            )
            tool_manager.context_edit_handler = guard

        # 01a0518b (graph-surface boundary d): node-qualified via
        # pending.node_id (the (None, raw_id) key must never appear on
        # this surface, review ruling condition 3) even though this path
        # needs NO barrier - unlike _stream_agent_node this method is
        # called from the executor's own direct resume generator (graph/
        # base.py's resume_from_checkpoint), not the live fan-out queue:
        # no concurrent sibling shares a queue with it, so it has the
        # same pull-chain guarantee as the chat/workspace surface.
        #
        # 7a gate review (verdict item 3): this is now load-bearing, not
        # hypothetical - self._coalesce_state can be genuinely non-None
        # here once worker/graph_resume.py's resume_graph_from_checkpoint
        # binds it from its own _ResumeDrainTap. The proof still holds:
        # resume_from_checkpoint's ay_pending/tw_pending loops resume
        # pending nodes SEQUENTIALLY, one _resume_agent_node call awaited
        # to completion before the next starts (never two concurrently
        # sharing this coalesce_state's own scoped_call_ids/tool_call_seq
        # writes), so nothing here can race a sibling's own resolver call
        # the way _stream_agent_node's live fan-out queue can.
        resolve_scoped_call = None
        if self._coalesce_state is not None:
            resolve_scoped_call = _make_node_scoped_call_resolver(
                self._coalesce_state, pending.node_id,
            )

        produced_messages: list[Message] = []
        capped: list[bool] = []
        wall_capped: list[bool] = []
        try:
            async for event in run_agent_turn(
                agent=agent,
                llm=llm,
                llm_model=llm_model,
                tool_manager=tool_manager,
                prompt=prompt,
                response_format=node.response_format,
                principal=self._principal,
                messages_out=produced_messages,
                capped_out=capped,
                wall_capped_out=wall_capped,
                artifact_storage=self._artifact_storage,
                turn_no=self._turn_no,
                # 01a0518b boundary (d): the graph-side ToolWaitPark
                # park-write path now exists - graph/base.py's
                # resume_from_checkpoint own `except ToolWaitPark` arms
                # (ay_pending and tw_pending loops) catch whatever this
                # raises (the former SAFETY GAP: a hardcoded False here,
                # matching _stream_agent_node's own former gap).
                tool_calls_as_claims_enabled=self._tool_calls_as_claims_enabled,
                resolve_scoped_call=resolve_scoped_call,
                tools=turn_tools,
                budget=soft_budget,
            ):
                yield self._wrap_event(event, pending.node_id, pending.iteration)
        except YieldToWorker as yld:
            # 01a06ca4: the resumed turn's OWN continuation yielded again
            # (e.g. a second ask_user, or a fresh approval gate) before
            # finishing - mirrors _stream_agent_node's own "stamp the in-
            # progress turn onto the exception" handling, so
            # graph/base.py's caller can rebuild a correct
            # _PendingAgentYield for a THIRD resume. Unlike
            # _stream_agent_node's first-ever dispatch (where
            # produced_messages alone IS the whole in-progress turn), a
            # resume's prompt already carries a PREFIX -- the PRIOR park's
            # rehydrated_assistant + THIS resume's own tool_result_msg --
            # that must be included too, or a third resume would silently
            # lose everything before this continuation's own new messages.
            # NOT new_user_msg: a stamp never carries the node's user input
            # (the next resume re-renders it), or that resume would see it
            # twice.
            if not yld.llm_messages:
                yld.llm_messages = [
                    m.model_dump(mode="json") for m in (
                        [*rehydrated_assistant, tool_result_msg]
                        + produced_messages
                    )
                ]
            # Compaction controls: the turn's own edits (beyond the stored +
            # prior park's the guard was rebuilt with) ride this re-park.
            new_edits = turn_edits[len(stored_edits):]
            if new_edits and not getattr(yld, "context_edits", None):
                yld.context_edits = [edit_to_dict(e) for e in new_edits]
            raise
        except ToolWaitPark as exc:
            # 01a0518b boundary (d): same stamp, same reasoning, as the
            # YieldToWorker arm above and _stream_agent_node's own
            # matching ToolWaitPark arm - the resumed turn's OWN
            # continuation dispatched a NEW claims batch before finishing,
            # so the prefix (the PRIOR park's rehydrated assistant + THIS
            # resume's own tool_result_msg) must be included, or
            # graph/base.py's tw_pending re-park would silently lose
            # everything before this continuation's own new messages, same
            # as the YieldToWorker case above. new_user_msg is deliberately
            # not stamped (see the rehydration above).
            if not exc.llm_messages:
                exc.llm_messages = [
                    m.model_dump(mode="json") for m in (
                        [*rehydrated_assistant, tool_result_msg]
                        + produced_messages
                    )
                ]
            # Compaction controls: same stamp as the YieldToWorker arm above.
            new_edits = turn_edits[len(stored_edits):]
            if new_edits and not getattr(exc, "context_edits", None):
                exc.context_edits = [edit_to_dict(e) for e in new_edits]
            raise

        all_new = [new_user_msg, *rehydrated_assistant, tool_result_msg, *produced_messages]
        new_edits = turn_edits[len(stored_edits):]
        # The prior park's edits (never persisted: that turn never ended) are
        # flushed with this turn's end, new ones or not.
        await self._persist_node_turn(
            pending.node_id, pending.iteration, all_new,
            context_edits=(
                [edit_to_dict(e) for e in turn_edits] if new_edits or parked_edits else None
            ),
        )

        if wall_capped:
            # Same rule as the live path: the resumed turn stopped at the agent's max_turn_seconds, so the node failed.
            raise TurnWallClockReached.after(
                agent_id=agent.id, max_turn_seconds=agent.max_turn_seconds, produced=produced_messages,
                subject=f"agent node {pending.node_id!r}",
            )

        if capped:
            # Same rule as the live path: the resumed turn stopped at the agent's max_tool_turns, so the node failed.
            raise ToolTurnCapReached.after(
                agent_id=agent.id, max_tool_turns=agent.max_tool_turns, produced=produced_messages,
                subject=f"agent node {pending.node_id!r}",
            )

        out_holder["output"] = self._agent_node_output(
            produced_messages, node.response_format,
            history + all_new, pending.iteration,
        )
