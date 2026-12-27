"""Agent-node turn machinery mixin for the graph executor.

It is a mixin: the methods read the executor's resolvers / principal / context and call sibling methods that remain on
``_BaseGraphExecutor``.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from primer.agent.context_edits import AnchoredMessage, HistoryEdit, edit_to_dict
from primer.agent.call_scope import current_interrupt
from primer.agent.context_tools import CTX_TOOLS
from primer.agent.loop import run_agent_turn
from primer.agent.parked_round import ParkedRound, finish_round
from primer.agent.prompt_render import render_system_prompt_or_raw
from primer.agent.soft_compaction import anchor_stream, build_soft_turn
from primer.agent.tool_manager import ToolExecutionManager
from primer.common.log import redact_credentials
from primer.graph._node_identity import current_graph_node_id
from primer.graph._node_refs import (
    _GraphStopped,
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


def _make_node_scoped_call_resolver(
    coalesce_state: "_CoalesceState", node_id: str,
) -> "Callable[[str], tuple[str, int]]":
    """Build the NODE-QUALIFIED resolver a graph node's tool-dispatch seam uses to turn a raw provider tool-call id into
    ``(scoped_id, record_seq)``.

    Graph-surface sibling of ``primer.session.dispatch._make_scoped_call_resolver``: SAME two-step lookup
    (``scoped_call_ids`` then ``tool_call_record_seq``), but keyed ``(node_id, raw_id)`` instead of ``(None, raw_id)`` -
    concurrent fan-out siblings of the SAME base node reuse raw provider ids, so ``node_id`` disambiguates them.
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
    """The tool round a pending entry carries. ``getattr``: ``_resume_agent_node`` is also handed a ``_PendingToolWait``
    (a claims batch is answered whole, so it has no round to finish).
    """
    return ParkedRound.from_record(getattr(pending, "completed_results", None), getattr(pending, "remaining_calls", None))


def _carried_scoped_ids(pending: Any, park: YieldToWorker) -> dict[str, str]:
    """The scoped ids of the round's calls that still wait after ``park``, a pause in the SAME round the entry
    ``pending`` carries.

    The entry's own ``remaining_scoped_call_ids``, kept for the calls ``park`` still names. The node's re-park carries
    them, instead of relying on the resume drain's stash, which runs only when the drain has a tap. A damaged map (not a
    dict) carries nothing.
    """
    known = getattr(pending, "remaining_scoped_call_ids", None)
    if not isinstance(known, dict):
        return {}
    return {call.id: known[call.id] for call in park.remaining_calls or [] if call.id in known}


def _strip_json_fences(text: str) -> str:
    """Strip a single wrapping markdown code fence from ``text``.

    Local models habitually wrap structured output in markdown fences even when a ``response_format`` JSON schema is
    requested - backends like LM Studio / llama.cpp treat the schema as a soft hint, not constrained decoding, so the
    fence survives. A plain ``json.loads`` then fails and the node's ``parsed`` is silently lost.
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

        The second argument is passed ONLY when the node declares one. The resolver is caller-supplied and the
        overwhelming majority take a single ``agent``; calling those with two arguments would break every graph without
        an override.
        """
        if node.profile_id:
            return await self._llm_resolver(agent, node.profile_id)
        return await self._llm_resolver(agent)

    async def _select_node_tool_manager(
        self, node: _AgentNodeRef, agent: "Agent",
    ) -> ToolExecutionManager:
        """Pick the tool manager for an agent node. A structured-output node (``response_format`` set) is offered NO
        tools: the workspace holder auto-injects tools into every node, and grammar-based providers (LM Studio /
        llama.cpp / Ollama) reject a forced json_schema combined with tools. Otherwise use the resolver, else an empty
        manager.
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
        """Build a NodeOutput from an agent turn's produced messages: the last assistant message's text, plus ``parsed``
        (JSON) when the node had a ``response_format``.

        ``parsed`` is the most recent assistant message (scanning from the end) whose text parses as the schema's JSON,
        not necessarily the LAST assistant message: a round that also carried a real tool call streams its structured
        answer as text, and a later plain-text answer would otherwise win the output.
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

        ``extra_scope`` carries per-fan-out-instance vars (``fanout_index``, ``fanout_item``) for synthesized
        invocations.
        """
        agent = await self._agent_resolver(node.agent_id)
        llm, llm_model = await self._resolve_node_llm(node, agent)
        tool_manager = await self._select_node_tool_manager(node, agent)

        # Render the input template -> single user-role Message.
        rendered = await off_loop(
            render_input_template, node.input_template, context=context, extra_scope=extra_scope
        )
        new_user_msg = Message(role="user", parts=[TextPart(text=rendered)])

        # Instance-qualified, same reasoning as the event-tagging line below - concurrent fan-out siblings of this SAME
        # agent node must not read/write the SAME history rows. Both storage backends key purely on whatever string
        # they're given, so this is the complete fix (no storage-layer change).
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

        # built FRESH for this dispatch, never cached - history_node_id is THIS call's fan-out-instance-qualified
        # identity (same value the event-tagging line below uses), and coalesce_state is re-bound every turn. None when
        # the executor never opted in (bind_coalesce_state was never called), which keeps _dispatch_tool_calls's own
        # gate a no-op - byte-identical to today's in-process behaviour.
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

        # Compaction controls: an agent with soft_compaction on runs its node turns with the soft layer installed - the
        # two ctx__ tools on the call, the anchored history, the note WITHOUT the automatic-compaction sentence (a node
        # has no hard trigger) - and the turn's edits persist with the turn's messages (or ride the park).
        # Structured-output nodes get NO tools at all (grammar providers refuse tools + json_schema), so they stay
        # byte-identical to today.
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
        interrupted: list[bool] = []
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
                interrupt=current_interrupt(),
                interrupted_out=interrupted,
                artifact_storage=self._artifact_storage,
                turn_no=self._turn_no,
                # _node_dispatch.py's own `except ToolWaitPark` arm catches whatever this raises. Without that arm a
                # park would fall into the dispatch loop's `except BaseException` and fail the node silently.
                tool_calls_as_claims_enabled=self._tool_calls_as_claims_enabled,
                resolve_scoped_call=resolve_scoped_call,
                await_dispatch_barrier=await_dispatch_barrier,
                tools=turn_tools,
                budget=soft_budget,
            ):
                # current_graph_node_id() is the fan-out-instance-qualified id (_stream_node sets it before calling in),
                # so concurrent siblings of this SAME agent node tag their streamed events distinctly instead of
                # colliding on the shared base node.id - see primer.graph._node_identity. Falls back to node.id when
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
            # The same stamp as in the YieldToWorker arm above: ToolWaitPark is no YieldToWorker subclass, and
            # _dispatch_as_claims leaves llm_messages unset. Without it the park would lose the in-progress assistant
            # tool_use message the resume needs.
            if not exc.llm_messages:
                exc.llm_messages = [
                    m.model_dump(mode="json") for m in produced_messages
                ]
            # Compaction controls: same stamp as the YieldToWorker arm above.
            new_edits = turn_edits[len(stored_edits):]
            if new_edits and not getattr(exc, "context_edits", None):
                exc.context_edits = [edit_to_dict(e) for e in new_edits]
            raise

        if interrupted:
            raise _GraphStopped         # a cut node records nothing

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

        ``decision`` is the payload the person's decision arrived as; anything that is no approval, ``None`` included,
        is a rejection. It is applied by the agent session's own helper
        (:func:`primer.worker.yield_runtime._resume_tool_approval`) with THIS node's manager and the executor's
        principal, so a graph gate has no rules of its own:

        * approved: the gated call runs with ``bypass_approval`` and its result is the answer. The inner tool of a
        ``system__call_tool`` park has its role checked again, and a principal stored with the park is never read;
        * else nothing runs, and the answer is the error result that says why;
        * a tool that pauses again (``YieldToWorker``) leaves, stamped with the node's in-progress turn and its round,
          and the
        node parks again on the tool's own event;
        * any other failure is an error result the node goes on from, and is logged.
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

        The prompt is rebuilt from the system prompt, the node's history, the input_template rendered again, the
        in-progress assistant turn and ``tool_result_msg``. That is ``None`` for the node's OWN approval gate:
        ``decision`` is applied here (:meth:`_answer_parked_approval`), because the approved call must run with THIS
        node's manager, and its ``tool_result`` event comes before the continued turn. A tool that pauses again leaves
        as its ``YieldToWorker``: nothing is answered or persisted, and the node parks again.

        An async GENERATOR that forwards every event of the continued turn; the final ``NodeOutput`` is in
        ``out_holder["output"]`` once it is drained.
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

        # The calls after the parked one run now, in order, with the node's own manager (each meets its own role floor
        # and approval gate), and their events are forwarded so the drain records them under their call rows. The model
        # is then sent ONE tool message answering every call of the round, once and in order. A later call that asks to
        # wait leaves with this turn and the round as it stands, and the node parks again on it.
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
        # pending.node_id is the fan-out-instance-qualified id this specific park record belongs to (node.id above is
        # the base node's DEFINITION - _resolve_node_def already collapsed the instance id to look it up), so it's the
        # authoritative key here, not a contextvar lookup - this method isn't necessarily called from the same dispatch
        # path that sets current_graph_node_id, and pending.node_id is already exactly right without depending on that
        # ambient state being set.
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
        # The node's own user message has ONE source: the input_template rendered just above; a parked stamp
        # (pending.llm_messages) is the turn WITHOUT it. A checkpoint of an older release can hold a stamp that begins
        # with it. No produced or tool message has the user role, so a leading user message is that stale copy: drop it.
        while rehydrated_assistant and rehydrated_assistant[0].role == "user":
            rehydrated_assistant.pop(0)
        prompt.extend(rehydrated_assistant)
        prompt.append(tool_result_msg)

        # Compaction controls: the resumed turn's soft layer. Its stored edits are the node's persisted ones PLUS the
        # prior park's (pending.context_edits: made by the earlier, never-finished turn, so not persisted yet). The
        # anchored region is the PERSISTED prefix only - the rehydrated prefix and the injected tool result are this
        # turn's not-yet-written messages (no anchors), exactly as in the first dispatch.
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

        # Node-qualified via pending.node_id: the (None, raw_id) key must never appear here. It needs NO barrier,
        # because resume_from_checkpoint resumes the pending nodes one after the other, outside the live queue, so no
        # sibling can race it.
        resolve_scoped_call = None
        if self._coalesce_state is not None:
            resolve_scoped_call = _make_node_scoped_call_resolver(
                self._coalesce_state, pending.node_id,
            )

        produced_messages: list[Message] = []
        capped: list[bool] = []
        wall_capped: list[bool] = []
        interrupted: list[bool] = []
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
                interrupt=current_interrupt(),
                interrupted_out=interrupted,
                artifact_storage=self._artifact_storage,
                turn_no=self._turn_no,
                # resume_from_checkpoint's own `except ToolWaitPark` arms (ay_pending and tw_pending loops) catch
                # whatever this raises.
                tool_calls_as_claims_enabled=self._tool_calls_as_claims_enabled,
                resolve_scoped_call=resolve_scoped_call,
                tools=turn_tools,
                budget=soft_budget,
            ):
                yield self._wrap_event(event, pending.node_id, pending.iteration)
        except YieldToWorker as yld:
            # The resumed turn yielded again before finishing. The stamp must hold the PRIOR park's assistant message
            # and THIS resume's tool_result_msg before the new messages, or a third resume would lose everything before
            # them. Not new_user_msg: a stamp never carries the node's user input.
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
            # The same stamp for a NEW batch of tool jobs: with the prefix, and without new_user_msg.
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

        if interrupted:
            raise _GraphStopped         # a cut node records nothing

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
