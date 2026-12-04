"""Continuation-stack frame model for the unified nested-yield resume flow.

When a yield (an approval gate or a yielding tool) is raised inside a
*nested* invocation - a subagent invoked via ``system__invoke_agent`` or
a child graph invoked via ``system__invoke_graph`` - the worker must be
able to park the whole chain of in-flight callers and later resume it
from the leaf back up to the root. This module owns the **data model**
for that chain: an ordered stack of frames, one per nested invocation,
plus the small outcome objects a resume walk produces.

The stack is ordered root-first (index 0 is the outermost caller, the
last element is the innermost / closest to the leaf yield). Each frame
captures exactly what a single layer needs to be rehydrated:

* :class:`AgentFrame` - a subagent turn-in-progress: its agent id, the
  mid-flight LLM message history, the tool_call_id that invoked it from
  its parent, and an :class:`AgentResumeContext` carrying the ambient
  ids/principal/tool surface needed to rebuild the agent.
* :class:`GraphFrame` - a child-graph invocation: the graph id, the
  child graph-session id (``gsid``), and the graph executor checkpoint.

The resume walk is implemented in this module: each frame kind provides
``resume_leaf`` / ``resume`` (the agent frame rehydrates the subagent
turn, the graph frame the child graph executor checkpoint) and the
stack is walked leaf-first up to the root.

Style mirrors :mod:`primer.worker.yield_runtime`: plain dataclasses with
``to_jsonable`` / ``from_jsonable`` round-tripping, I/O kept at the edges.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from primer.graph.invoke_graph import ChildGraphFailed, resume_invoke_graph
from primer.common.log import redact_credentials
from primer.model.chat import ToolCallPart, ToolResultPart, ToolTurnCapReached, TurnStreamFailure, TurnWallClockReached
from primer.model.principal import PrincipalRef
from primer.model.yield_ import YieldToWorker
from primer.worker.yield_resume_registry import (
    ResumeContext,
    get_resume_hook,
)
from primer.worker.yield_runtime import classify_approval_payload, resume_call_tool_dispatch


# ===========================================================================
# Resume context
# ===========================================================================


@dataclass
class AgentResumeContext:
    """Ambient ids + tool surface needed to rebuild a parked subagent turn.

    Carried inside an :class:`AgentFrame` so that, on resume, the worker can
    reconstruct the agent runtime as it stood when the nested yield was raised
    - same session/workspace/chat binding, same registered tools - but NOT with
    an identity read from it: see ``principal`` and ``initiated_by``.

    Attributes
    ----------
    session_id
        The session the (sub)agent turn runs under.
    workspace_id
        The workspace the agent is bound to.
    chat_id
        The chat the turn belongs to, or ``None`` for a pure session turn.
    principal
        The principal STRING the run was started with (``run_subagent``'s
        ``principal``; ``invoke_agent`` hands none, so ``None``). It is never read
        on a resume: the worker hands the resumed subagent a context with it
        cleared (``build_invocation_services``). It is what every tool call of a
        run is handed as ``provider.call(principal=...)`` and ``ctx.principal``
        (an MCP toolset picks a user's OAuth credentials by it), and a park can
        store any string.
    tools
        The agent's registered tool ids (e.g. ``"system__ask_user"``).
    initiated_by
        The invoker of the run that started this subagent (:class:`PrincipalRef`),
        stamped by ``run_subagent`` from the calling run's context; the subagent's
        first run is ranked by it. A RESUME does not rank by it: the worker hands
        the resumed subagent the principal its parent session runs as
        (``build_invocation_services``), so a stale or missing value in a park
        cannot change who the run is. ``None`` on frames parked before this field
        existed; a context that names no initiator is an unattributed user, never
        the system principal.
    turn_no
        The enclosing session turn's own turn number (01a0518b), threaded
        so a resumed subagent turn's tool dispatch stamps the SAME turn_no
        it started with, not a freshly-minted one - a nested call belongs
        to the OUTER turn. ``None`` on frames parked before this field
        existed, or when the enclosing dispatch never resolved one.
    delegate_run_id
        The id minted when this delegated run started (``run_subagent``), so the records a resumed run writes carry the
        SAME ``payload["delegate_run_id"]`` as the ones it wrote before it parked. ``None`` on frames parked before this
        field existed: the resume mints a fresh one.
    delegate_parent_run_id
        The run id of the run whose tool call delegated to this one (``None`` when the parent turn itself did), the
        timeline's nesting anchor.
    delegate_node_id
        The graph node (fan-out-instance-qualified, ``worker[0]``) whose agent made the delegating call, so a resumed run's records
        keep the ``payload["delegate_node_id"]`` that tells fan-out siblings sharing a raw call id apart (ticket 01a11cca). ``None``
        outside a graph, and on frames parked before this field existed.
    prompt
        The task the parent gave this subagent. A resumed model request starts
        with the same user message as the first request. ``None`` only on
        frames parked before this field existed.
    workspace_instructions
        The workspace's agents.md text captured when the subagent started, so
        every resumed request rebuilds the same workspace instruction section.
    context_edits
        The run's recorded soft-compaction history edits (compaction controls),
        as HistoryEdit dicts (op, anchors, text, summary_anchor,
        after_messages), saved beside the frame's ``llm_messages``. ``None``
        means none (and frames parked before this field existed).
    """

    session_id: str
    workspace_id: str
    chat_id: str | None
    principal: str | None
    tools: list[str]
    initiated_by: "PrincipalRef | None" = None
    turn_no: int | None = None
    delegate_run_id: str | None = None
    delegate_parent_run_id: str | None = None
    delegate_node_id: str | None = None
    prompt: str | None = None
    workspace_instructions: str | None = None
    context_edits: list[dict[str, Any]] | None = None

    def to_jsonable(self) -> dict[str, Any]:
        """Render to a JSON-safe dict."""
        return {
            "session_id": self.session_id,
            "workspace_id": self.workspace_id,
            "chat_id": self.chat_id,
            "principal": self.principal,
            "tools": list(self.tools),
            "initiated_by": (
                self.initiated_by.model_dump(mode="json")
                if self.initiated_by is not None
                else None
            ),
            "turn_no": self.turn_no,
            "delegate_run_id": self.delegate_run_id,
            "delegate_parent_run_id": self.delegate_parent_run_id,
            "delegate_node_id": self.delegate_node_id,
            "prompt": self.prompt,
            "workspace_instructions": self.workspace_instructions,
            "context_edits": list(self.context_edits) if self.context_edits is not None else None,
        }

    @classmethod
    def from_jsonable(cls, data: dict[str, Any]) -> "AgentResumeContext":
        raw_initiated_by = data.get("initiated_by")
        return cls(
            session_id=data["session_id"],
            workspace_id=data["workspace_id"],
            chat_id=data.get("chat_id"),
            principal=data["principal"],
            tools=list(data.get("tools") or []),
            initiated_by=(
                PrincipalRef.model_validate(raw_initiated_by)
                if raw_initiated_by is not None
                else None
            ),
            turn_no=data.get("turn_no"),
            delegate_run_id=data.get("delegate_run_id"),
            delegate_parent_run_id=data.get("delegate_parent_run_id"),
            delegate_node_id=data.get("delegate_node_id"),
            prompt=data.get("prompt"),
            workspace_instructions=data.get("workspace_instructions"),
            context_edits=list(data.get("context_edits") or []) or None,
        )


# ===========================================================================
# Frames
# ===========================================================================


@dataclass
class AgentFrame:
    """One nested subagent turn-in-progress on the continuation stack.

    The five data fields are positional in order
    ``(agent_id, llm_messages, tool_call_id, depth, context)`` so callers
    can construct positionally; ``kind`` is a non-positional discriminator
    defaulting to ``"agent"`` (it never needs to be passed in).

    Attributes
    ----------
    agent_id
        The subagent's id.
    llm_messages
        Mid-flight LLM message history up to and including the assistant
        message that raised the nested yield. Canonical Primer dict format.
    tool_call_id
        The tool_call_id by which this agent was invoked from its parent
        frame (the ``system__invoke_agent`` call), used to thread the
        child's result back up on resume.
    depth
        Nesting depth (root invocation = 0, deeper = larger). Carried for
        loop-guarding and diagnostics.
    context
        The :class:`AgentResumeContext` for rebuilding this agent.
    """

    agent_id: str
    llm_messages: list[dict[str, Any]]
    tool_call_id: str
    depth: int
    context: AgentResumeContext
    kind: str = field(default="agent")

    def to_jsonable(self) -> dict[str, Any]:
        """Render to a JSON-safe dict for persistence in the park blob."""
        return {
            "kind": self.kind,
            "agent_id": self.agent_id,
            "llm_messages": list(self.llm_messages),
            "tool_call_id": self.tool_call_id,
            "depth": self.depth,
            "context": self.context.to_jsonable(),
        }

    @classmethod
    def from_jsonable(cls, data: dict[str, Any]) -> "AgentFrame":
        return cls(
            agent_id=data["agent_id"],
            llm_messages=list(data.get("llm_messages") or []),
            tool_call_id=data["tool_call_id"],
            depth=int(data["depth"]),
            context=AgentResumeContext.from_jsonable(data["context"]),
        )

    async def resume_leaf(
        self,
        leaf: Any,
        payload: Any,
        services: Any,
        fired_key: str | None = None,
        gate_id: str | None = None,
        leaf_tool_call_id: str | None = None,
    ) -> "FrameOutcome":
        """Resolve this frame's OWN leaf when it is the innermost frame.

        ``fired_key`` and ``gate_id`` are not used: an agent frame's leaf is exact.

        The leaf belongs to this subagent's own tool call (an approval gate or
        a yielding tool it raised), so it is resolved via :func:`apply_leaf`
        against this frame's tool context.

        If that re-dispatch itself re-parks (an approved gated tool raised a
        fresh yield), THIS subagent's turn has NOT advanced: the same tool_use
        is now awaiting the tool's own event instead of approval, so this
        ``AgentFrame`` must be RETAINED. The re-dispatched tool yields a BARE
        :class:`~primer.model.yield_.YieldToWorker` (its ``.frames`` is empty),
        so we PREPEND ``self`` (unchanged) onto the re-yield's frames before
        propagating the :class:`Reparked`; otherwise the in-flight subagent
        frame would be dropped by the continuation walk. Otherwise
        ``apply_leaf`` returned the resolved
        :class:`~primer.model.chat.ToolResultPart` for the leaf, which is
        threaded straight into :meth:`resume` to continue the subagent turn.
        """
        leaf_result = await apply_leaf(
            self,
            leaf,
            payload,
            services,
            **(
                {"leaf_tool_call_id": leaf_tool_call_id}
                if leaf_tool_call_id is not None
                else {}
            ),
        )
        if isinstance(leaf_result, Reparked):
            ny = leaf_result.new_yield
            ny.frames = [self] + list(getattr(ny, "frames", None) or [])
            return leaf_result
        return await self.resume(leaf_result, services)

    async def resume(self, child_result: Any, services: Any) -> "FrameOutcome":
        """Resume this agent turn with a completed child's result.

        Delegates to ``services.resume_subagent`` - which rehydrates the
        subagent's mid-flight ``llm_messages``, appends ``child_result`` as the
        resolved tool result for this frame's pending ``tool_call_id``, and
        re-runs the turn. On a clean finish it returns the subagent's final
        assistant text; if the turn raises a fresh nested yield it re-raises
        :class:`~primer.model.yield_.YieldToWorker` (with a new ``AgentFrame``
        already prepended).

        Returns a :class:`Reparked` if the subagent re-yielded, else a
        :class:`Completed` carrying a :class:`ToolResultPart` (keyed by this
        frame's ``tool_call_id``) whose JSON ``output`` wraps the final text
        under an ``"output"`` key.
        """
        try:
            text = await services.resume_subagent(
                agent_id=self.agent_id,
                context=self.context,
                llm_messages=self.llm_messages,
                child_result=child_result,
                depth=self.depth,
                invoke_tool_call_id=self.tool_call_id,
            )
        except YieldToWorker as yld:
            return Reparked(new_yield=yld)
        except ToolTurnCapReached as exc:
            # 01a1095e: the resumed subagent stopped at its own max_tool_turns; the parent is told, with the text so far
            # (the same body the live path's invoke_agent handler sends).
            return Completed(
                value=ToolResultPart(id=self.tool_call_id, output=json.dumps(exc.result_body()), error=True)
            )
        except TurnWallClockReached as exc:
            # The resumed subagent stopped at its own max_turn_seconds; same handling as the tool-turn cap above.
            return Completed(
                value=ToolResultPart(id=self.tool_call_id, output=json.dumps(exc.result_body()), error=True)
            )
        except TurnStreamFailure as exc:
            # 01a070d6: same reasoning as run_subagent's own first-dispatch
            # caller (primer.toolset.system._invoke_agent_handler) - without
            # this, a subagent continuation whose LLM connection failed
            # resolves this frame as a SUCCESSFUL empty-string tool result,
            # with nothing telling the parent turn the subagent's own LLM
            # call actually failed.
            return Completed(
                value=ToolResultPart(
                    id=self.tool_call_id,
                    output=json.dumps({
                        "error": f"subagent LLM stream failed: {redact_credentials(exc.error.message)}",
                    }),
                    error=True,
                )
            )
        return Completed(
            value=ToolResultPart(
                id=self.tool_call_id,
                output=json.dumps({"output": text}),
                error=False,
            )
        )


@dataclass
class GraphFrame:
    """One nested child-graph invocation on the continuation stack.

    Attributes
    ----------
    graph_id
        The invoked graph's id.
    gsid
        The child graph-session id.
    checkpoint
        The graph executor checkpoint (JSON-able), produced by the graph's
        snapshot so the mid-flight executor can be rehydrated on resume.
    tool_call_id
        The AGENT's ``system__invoke_graph`` call id - the id this graph was
        invoked under from its parent frame. Used as the result
        :class:`~primer.model.chat.ToolResultPart`'s id (so the resumed graph
        output pairs with the agent's tool_use) and as the frame's identity
        for result pairing.
    node_tcid
        The CHILD graph's parked-node tcid - the tool_call_id of the node
        INSIDE the child graph that raised the leaf yield. Passed as
        ``resumed_tcid`` to :func:`resume_invoke_graph` so the child executor
        delivers the resume to the right parked node. Distinct from
        ``tool_call_id`` (the caller-result id).
    """

    graph_id: str
    gsid: str
    checkpoint: dict[str, Any]
    tool_call_id: str
    node_tcid: str | None = None
    kind: str = field(default="graph")

    def to_jsonable(self) -> dict[str, Any]:
        """Render to a JSON-safe dict for persistence in the park blob."""
        return {
            "kind": self.kind,
            "graph_id": self.graph_id,
            "gsid": self.gsid,
            "checkpoint": dict(self.checkpoint),
            "tool_call_id": self.tool_call_id,
            "node_tcid": self.node_tcid,
        }

    @classmethod
    def from_jsonable(cls, data: dict[str, Any]) -> "GraphFrame":
        return cls(
            graph_id=data["graph_id"],
            gsid=data["gsid"],
            checkpoint=dict(data.get("checkpoint") or {}),
            tool_call_id=data["tool_call_id"],
            node_tcid=data.get("node_tcid"),
        )

    def answered_entry(
        self,
        leaf: Any,
        fired_key: str | None,
        gate_id: str | None = None,
    ) -> tuple[str | None, str | None]:
        """``(tool_call_id, event_key)`` of the child's pending entry a reply answered.

        The leaf is the child's PRIMARY projection (its first pending entry), but the child may have several gates pending and every one of them is offered to
        the operator: the pending list, the respond routes and the channel prompts name any sibling. The key the reply FIRED (``fired_key``, the parked row's
        ``resume_event_key``) names the entry that was answered, and its own ``tool_call_id`` is the one to resume; when it names none of the child's pending
        entries (a row flipped before the key was stamped, a key that belongs to an outer frame) the leaf decides, as it always did.
        """
        if fired_key or gate_id:
            from primer.session.pending_gates import resolve_pending_gate

            entry = resolve_pending_gate(
                {"graph_checkpoint": self.checkpoint},
                tool_call_id=self.node_tcid or getattr(leaf, "tool_call_id", None) or "",
                event_key=fired_key,
                gate_id=gate_id,
            )
            if entry is not None:
                return entry.get("tool_call_id") or self.node_tcid, entry.get("event_key")
        return self.node_tcid, getattr(leaf, "event_key", None)

    def _nested_answered_entry(
        self,
        *,
        node_tcid: str | None,
        answered_key: str | None,
        gate_id: str | None,
    ) -> dict[str, Any] | None:
        """The selected child entry when it carries a deeper continuation."""
        from primer.model.yield_ import gate_id_of
        from primer.session.gate_token import gate_token_matches
        from primer.session.pending_gates import pending_entries

        matches = pending_entries(
            self.checkpoint,
            "pending_agent_yields",
            tool_call_id=node_tcid,
            event_key=answered_key,
        )
        if gate_id is not None:
            matches = [
                entry
                for entry in matches
                if gate_token_matches(
                    gate_id_of(entry.get("resume_metadata")), gate_id
                )
            ]
        return next(
            (
                entry
                for entry in matches
                if entry.get("frames") and entry.get("leaf")
            ),
            None,
        )

    async def resume_leaf(
        self,
        leaf: Any,
        payload: Any,
        services: Any,
        fired_key: str | None = None,
        gate_id: str | None = None,
        leaf_tool_call_id: str | None = None,
    ) -> "FrameOutcome":
        """Resolve this graph's OWN leaf when it is the innermost frame.

        The entry that was ANSWERED is selected by ``fired_key`` (see :meth:`answered_entry`), else by the leaf. ``gate_id`` is the gate the decision named, read from the RAW wake by the walk (``payload`` is the
        classified one, which no longer carries it) and handed to the child's resume: sibling gates can share the key, and a gated inner call runs with the approval bypassed (security review of #724, round 3).

        The leaf belongs to a node INSIDE this child graph, so only the graph's
        own resume can resolve it. Rehydrate the child executor
        (``services.resolve_graph`` + ``services.build_child_graph_executor``).
        When the selected pending agent entry carries its own ``frames`` and
        ``leaf``, run that nested continuation first and deliver only its
        completed ``invoke_agent`` result into the graph node; a re-yield
        advances that entry's checkpoint without resuming the node. Otherwise
        compute the node's ``agent_tool_result`` from the raw ``payload`` via
        ``services.graph_agent_tool_result`` (None for approval/verdict leaves).
        Then hand BOTH the raw ``payload`` and completed
        ``agent_tool_result`` to :func:`resume_invoke_graph`, with the session
        and toolset resolver the ``services`` bundle carries (the
        ``ResumeContext`` of a value-yielding ``tool_call`` node inside the
        child).

        Returns a :class:`Reparked` if the child graph raised a fresh yield,
        else a :class:`Completed` carrying a :class:`ToolResultPart` (keyed by
        this frame's ``tool_call_id``) whose JSON ``output`` wraps the graph's
        final text under an ``"output"`` key. A child that ends ``failed``
        completes with an ERROR result instead (:meth:`_failed_result`).
        """
        del leaf_tool_call_id
        graph = await services.resolve_graph(self.graph_id)
        child = await services.build_child_graph_executor(graph, self.gsid)
        # WHICH gate of the child this reply answers: two siblings of the child's superstep can share ``node_tcid``, and a raw id alone resumed every one of
        # them (C-033 round 2); the leaf is the child's primary, so a reply for another sibling needs the key it fired (round 3, ticket 01a11fc6-0cce).
        node_tcid, answered_key = self.answered_entry(leaf, fired_key, gate_id)
        nested_entry = self._nested_answered_entry(
            node_tcid=node_tcid,
            answered_key=answered_key,
            gate_id=gate_id,
        )
        if nested_entry is not None:
            from primer.model.chat import Message
            from primer.worker.continuation import (
                Repark,
                checkpoint_with_reparked_agent_yield,
                resume_pending_agent_yield,
            )

            nested = await resume_pending_agent_yield(
                nested_entry,
                payload,
                services,
                fired_key=answered_key,
                gate_id=gate_id,
            )
            if isinstance(nested, Repark):
                advanced = checkpoint_with_reparked_agent_yield(
                    self.checkpoint, nested_entry, nested
                )
                child.restore_state(advanced)
                return self._repark_with_advanced_frame(
                    child._build_pending_park_yield()
                )
            agent_tool_result = Message(
                role="tool", parts=[nested.tool_result]
            )
        else:
            agent_tool_result = await services.graph_agent_tool_result(
                self.checkpoint, node_tcid, payload, event_key=answered_key,
            )
        try:
            out, repark = await resume_invoke_graph(
                child=child,
                checkpoint=self.checkpoint,
                payload=payload,
                resumed_tcid=node_tcid,
                resumed_event_key=answered_key,
                **({"resumed_gate_id": gate_id} if gate_id is not None else {}),
                **(
                    {"resumed_agent_entry": nested_entry}
                    if nested_entry is not None
                    else {}
                ),
                agent_tool_result=agent_tool_result,
                resume_session_id=services.session_id,
                resolve_provider=services.resolve_provider,
            )
        except ChildGraphFailed as failed:
            return self._failed_result(failed)
        if repark is not None:
            return self._repark_with_advanced_frame(repark)
        return Completed(
            value=ToolResultPart(
                id=self.tool_call_id,
                output=json.dumps({"output": out}),
                error=False,
            )
        )

    def _failed_result(self, failed: ChildGraphFailed) -> "Completed":
        """The child graph ended ``failed``: the agent's ``invoke_graph`` call gets an ERROR result.

        Delivered as a finished result (the call is over), keyed by this frame's ``tool_call_id`` like a success, so
        the model learns the call was refused or crashed instead of reading an empty output.
        """
        return Completed(
            value=ToolResultPart(id=self.tool_call_id, output=failed.result_json(), error=True)
        )

    def _repark_with_advanced_frame(self, repark: Any) -> "Reparked":
        """Re-park the child graph on its NEXT gate, retaining this frame.

        When ``resume_invoke_graph`` returns a re-yield (the child graph hit
        ANOTHER gate), that re-yield carries the child executor's NEW
        ``graph_checkpoint`` and its new gate node id (``tool_call_id``) but its
        ``.frames`` is empty - it does NOT carry THIS ``invoke_graph`` frame. The
        ``GraphFrame`` (the caller's invoke_graph call) must persist across the
        child's gates with its checkpoint ADVANCED, else the continuation walk
        would drop the in-flight child graph. Build an UPDATED ``GraphFrame``
        (advanced checkpoint + new gate node id; same caller-result
        ``tool_call_id``) and PREPEND it onto the re-yield's frames.
        """
        advanced = GraphFrame(
            graph_id=self.graph_id,
            gsid=self.gsid,
            checkpoint=getattr(repark, "graph_checkpoint", None) or self.checkpoint,
            tool_call_id=self.tool_call_id,
            node_tcid=getattr(repark, "tool_call_id", None) or self.node_tcid,
        )
        repark.frames = [advanced] + list(getattr(repark, "frames", None) or [])
        return Reparked(new_yield=repark)

    async def resume(self, child_result: Any, services: Any) -> "FrameOutcome":
        """Resume this child graph with a completed child's result.

        Rehydrates the child graph executor (``services.resolve_graph`` +
        ``services.build_child_graph_executor``), wraps ``child_result`` as a
        tool-role :class:`~primer.model.chat.Message`, and delegates to
        :func:`~primer.graph.invoke_graph.resume_invoke_graph` to deliver it to
        the parked node and drive the graph forward.

        Returns a :class:`Reparked` if the graph raised a fresh yield, else a
        :class:`Completed` carrying a :class:`ToolResultPart` (keyed by this
        frame's ``tool_call_id``) whose JSON ``output`` wraps the graph's final
        text under an ``"output"`` key.
        """
        from primer.model.chat import Message

        # This path carries no fired key and no leaf (a finished deeper frame's result is all it has), so when the child has several pending entries that
        # share ``node_tcid`` it cannot say which one the result belongs to: it fails closed (the raise ends the walk: the agent path's `resume_engine_session` answers with a `continuation resume failed` tool result, the graph path fails the turn; no live path reaches it today)
        # instead of resuming whichever sibling the raw id met first (C-033 round 3, ticket 01a11fc6-0cce).
        from primer.session.pending_gates import enumerate_pending_gates

        sharing = [e for e in enumerate_pending_gates({"graph_checkpoint": self.checkpoint}) if e.get("tool_call_id") == self.node_tcid]
        if len(sharing) > 1:
            raise RuntimeError(
                f"GraphFrame.resume cannot tell which of {len(sharing)} pending entries of graph {self.graph_id!r} that share tool_call_id "
                f"{self.node_tcid!r} the finished result belongs to; only the innermost frame, which has the leaf, resumes a sibling"
            )
        graph = await services.resolve_graph(self.graph_id)
        child = await services.build_child_graph_executor(graph, self.gsid)
        agent_tool_result = Message(role="tool", parts=[child_result])
        # No session or resolver, because nothing reaches this today. A child
        # graph parks through ``_build_pending_park_exception``, which builds a
        # FRESH YieldToWorker (``frames == []``), so the GraphFrame that
        # ``run_invoke_graph`` pushes is always the INNERMOST frame, and
        # ``resume_continuation`` calls ``resume_leaf`` on the innermost frame
        # and ``resume`` only on the frames outside it. Only a GraphFrame with a
        # deeper frame under it would get here, and then it would deliver that
        # frame's finished result as ``agent_tool_result``: no value-yielding
        # tool_call hook runs, so there is no ResumeContext to fill.
        try:
            out, repark = await resume_invoke_graph(
                child=child,
                checkpoint=self.checkpoint,
                payload=None,
                resumed_tcid=self.node_tcid,
                agent_tool_result=agent_tool_result,
            )
        except ChildGraphFailed as failed:
            return self._failed_result(failed)
        if repark is not None:
            return self._repark_with_advanced_frame(repark)
        return Completed(
            value=ToolResultPart(
                id=self.tool_call_id,
                output=json.dumps({"output": out}),
                error=False,
            )
        )


Frame = AgentFrame | GraphFrame


# ===========================================================================
# Outcomes
# ===========================================================================


@dataclass(frozen=True)
class Completed:
    """A frame's resume produced a final value (the turn/graph finished).

    The ``completed`` discriminator is ``True`` so a resume walk can branch
    on a single boolean without isinstance-checking.
    """

    value: Any
    completed: bool = field(default=True)


@dataclass(frozen=True)
class Reparked:
    """A frame's resume raised a fresh yield (it must be re-parked).

    The ``completed`` discriminator is ``False``; ``new_yield`` carries the
    yield the frame raised, which the walk re-parks upward.
    """

    new_yield: Any
    completed: bool = field(default=False)


# A frame resume yields one of these two outcomes.
FrameOutcome = Completed | Reparked


# ===========================================================================
# Serialisation
# ===========================================================================


def frames_to_jsonable(frames: list[Frame]) -> list[dict[str, Any]]:
    """Serialise an ordered frame stack to a JSON-safe list of dicts.

    Order is preserved (root-first). Each frame is rendered by its own
    ``to_jsonable`` which stamps the ``kind`` discriminator.
    """
    return [f.to_jsonable() for f in frames]


def frames_from_jsonable(blobs: list[dict[str, Any]]) -> list[Frame]:
    """Reconstruct an ordered frame stack from its JSON-able form.

    Dispatches on each blob's ``kind`` discriminator. Order is preserved.
    Raises ``ValueError`` on an unknown ``kind`` rather than silently
    dropping a frame (a corrupt/partial resume is better surfaced loudly).
    """
    out: list[Frame] = []
    for blob in blobs:
        kind = blob.get("kind")
        if kind == "agent":
            out.append(AgentFrame.from_jsonable(blob))
        elif kind == "graph":
            out.append(GraphFrame.from_jsonable(blob))
        else:
            raise ValueError(f"unknown frame kind {kind!r}")
    return out


# ===========================================================================
# Leaf application
# ===========================================================================


async def apply_leaf(
    inner_frame: Frame,
    leaf: Any,
    payload: Any,
    services: Any,
    *,
    leaf_tool_call_id: str | None = None,
) -> "FrameOutcome":
    """Apply a resume ``payload`` to the leaf yield inside ``inner_frame``.

    Resolves the leaf - the innermost yielding tool or approval gate - with
    ``payload`` and returns either:

    * a :class:`ToolResultPart` carrying the resolved tool result (which the
      resume walk threads back into ``inner_frame`` as the result for its
      pending tool call), or
    * a :class:`Reparked` when an *approved* tool re-dispatch itself raises a
      fresh :class:`YieldToWorker` (the leaf becomes a new park to resolve).

    Two leaf shapes are handled, mirroring the flat-session resume paths in
    :mod:`primer.worker.yield_runtime` (``_resume_tool_approval``) and
    :mod:`primer.worker.pool` (the yielding-tool hook dispatch):

    ``_approval`` leaf
        Classify ``payload`` via :func:`classify_approval_payload`. On
        ``approved`` rebuild the original :class:`ToolCallPart` from
        ``leaf.resume_metadata["original_call"]`` and re-dispatch it through
        the innermost host's tool manager with ``bypass_approval=True``. A
        park ``system__call_tool`` wrote (``via_call_tool``) names the INNER
        tool instead, which that manager cannot route: it re-runs through
        :func:`~primer.worker.yield_runtime.resume_call_tool_dispatch`, the
        session path's re-run, with that manager's context (the subagent's
        session and turn, ranked as its parent session), the inner role
        checked again. If either raises :class:`YieldToWorker` return a
        :class:`Reparked`. On any non-approved decision synthesise the
        fail-closed error result.

    yielding-tool leaf (``ask_user`` / ``sleep`` / ``watch_files`` /
    ``subscribe_to_trigger``)
        Look up the tool's resume hook by name, run it (awaiting if it returns
        a coroutine), and wrap its output in a :class:`ToolResultPart` keyed by
        the leaf tool's own pending ``tool_call_id``. The frame's
        ``tool_call_id`` belongs to its parent's ``invoke_agent`` call and is
        only used when the completed subagent result unwinds outward.
    """
    if leaf.tool_name == "_approval":
        metadata = leaf.resume_metadata or {}
        original_raw = metadata.get("original_call") or {}
        original_call = ToolCallPart(
            id=original_raw.get("id", "unknown"),
            name=original_raw.get("name", "unknown"),
            arguments=original_raw.get("arguments") or {},
        )
        decision, reason, _kind = classify_approval_payload(payload)
        if decision == "approved":
            tool_manager = await services.build_subagent_toolmanager(
                inner_frame.context, agent_id=inner_frame.agent_id,
            )
            # A gate ``system__call_tool`` raised parks the INNER tool's bare
            # name, which the subagent's manager cannot route (its tools need
            # not list it): the inner tool re-runs through the re-run the
            # session path uses, as this subagent (the context of its resumed
            # manager, the inner role checked again, nothing stored with the
            # park read). Any pause, nested or not, parks the chain again: this
            # walk's re-park keeps every frame.
            via = metadata.get("via_call_tool")
            try:
                if via is not None:
                    return await resume_call_tool_dispatch(
                        via=via,
                        original_call=original_call,
                        tool_manager=tool_manager,
                    )
                return await tool_manager.execute(
                    original_call, bypass_approval=True
                )
            except YieldToWorker as yld:
                return Reparked(new_yield=yld)
        return ToolResultPart(
            id=original_call.id,
            output=json.dumps({
                "rejected": True,
                "reason": reason or "(no reason supplied)",
                "tool_name": original_call.name,
                "arguments": original_call.arguments,
            }),
            error=True,
        )

    hook = get_resume_hook(leaf.tool_name)
    pending_call_id = leaf_tool_call_id or inner_frame.tool_call_id
    hook_result = hook(
        leaf.resume_metadata,
        payload,
        ResumeContext(
            tool_name=leaf.tool_name,
            tool_call_id=pending_call_id,
            # The session being resumed and the registry's toolset resolver,
            # as the agent-session resume builds them. ``AgentFrame`` carries
            # neither, so they come from the services bundle (``None`` only
            # for a bundle built without a session or a registry).
            session_id=services.session_id,
            resolve_provider=services.resolve_provider,
        ),
    )
    if asyncio.iscoroutine(hook_result):
        hook_result = await hook_result
    return ToolResultPart(
        id=pending_call_id,
        output=hook_result.output,
        error=hook_result.is_error,
    )


__all__ = [
    "AgentFrame",
    "AgentResumeContext",
    "Completed",
    "Frame",
    "FrameOutcome",
    "GraphFrame",
    "Reparked",
    "apply_leaf",
    "frames_from_jsonable",
    "frames_to_jsonable",
]
