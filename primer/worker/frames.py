"""Continuation-stack frame model for the unified nested-yield resume flow.

A yield raised inside a nested invocation (subagent or child graph) parks the whole chain as a stack of frames, root
first: :class:`AgentFrame` and :class:`GraphFrame`, each holding what one layer needs to be rehydrated, walked leaf
first on resume. Plain dataclasses with ``to_jsonable`` / ``from_jsonable``, I/O kept at the edges.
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
    """Ambient ids and tool surface needed to rebuild a parked subagent turn, with NO identity read from it on resume.

    A resume hands the subagent a context with ``principal`` cleared and ranks it as its parent session, not by
    ``initiated_by``, so a stale or missing value in a park cannot change who the run is; a context naming no initiator
    is an unattributed user, never system. ``principal`` is what tool calls are handed (an MCP toolset picks OAuth
    credentials by it). ``turn_no`` is the outer turn's. ``delegate_*`` keep the run's records on one run id and tell
    fan-out siblings apart; ``prompt``, ``workspace_instructions`` and ``context_edits`` rebuild the same request. Old
    frames have ``None``.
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

    The five data fields are positional, ``(agent_id, llm_messages, tool_call_id, depth, context)``; ``kind`` is not.
    ``tool_call_id`` is the parent's ``system__invoke_agent`` call, ``depth`` is 0 at the root.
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
        """Resolve this frame's OWN leaf when it is the innermost frame (``fired_key`` and ``gate_id`` are unused).

        If the re-dispatch re-parks, this turn has NOT advanced, so ``self`` is PREPENDED onto the re-yield's frames:
        the bare :class:`~primer.model.yield_.YieldToWorker` has none, and the continuation walk would drop the
        in-flight subagent frame.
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
        """Resume this agent turn with a completed child's result, through ``services.resume_subagent``.

        Returns :class:`Reparked` if the subagent re-yielded, else :class:`Completed` with a :class:`ToolResultPart`
        keyed by this frame's ``tool_call_id`` whose JSON ``output`` wraps the final text under ``"output"``.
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
            # The resumed subagent stopped at its own max_tool_turns; the parent is told, with the text so far (the body
            # the live path's invoke_agent handler sends).
            return Completed(
                value=ToolResultPart(id=self.tool_call_id, output=json.dumps(exc.result_body()), error=True)
            )
        except TurnWallClockReached as exc:
            # The resumed subagent stopped at its own max_turn_seconds; same handling as the tool-turn cap above.
            return Completed(
                value=ToolResultPart(id=self.tool_call_id, output=json.dumps(exc.result_body()), error=True)
            )
        except TurnStreamFailure as exc:
            # As run_subagent's first-dispatch caller does (primer.toolset.system._invoke_agent_handler): without this,
            # a continuation whose LLM connection failed resolves as a SUCCESSFUL empty tool result, with nothing
            # telling the parent the subagent's LLM call failed.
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

    ``tool_call_id`` is the AGENT's ``system__invoke_graph`` call: the result part's id and the frame's identity for
    pairing. ``node_tcid`` is the CHILD graph's parked-node call, passed as ``resumed_tcid`` so the resume reaches the
    right node.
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

        The leaf is the child's PRIMARY projection, but any pending gate is offered to the operator, so ``fired_key``
        (the key the reply fired) names the entry that was answered; when it names none of them, the leaf decides.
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

        The answered entry is picked by ``fired_key`` (:meth:`answered_entry`), else the leaf; ``gate_id``, from the RAW
        wake, goes to the child's resume because sibling gates can share the key and a gated inner call runs with
        approval bypassed. An agent entry with its own ``frames`` runs that continuation first. A child that ends
        ``failed`` completes with an ERROR result (:meth:`_failed_result`).
        """
        del leaf_tool_call_id
        graph = await services.resolve_graph(self.graph_id)
        child = await services.build_child_graph_executor(graph, self.gsid)
        # WHICH gate of the child this reply answers: two siblings of the child's superstep can share ``node_tcid``, and
        # a raw id alone resumed every one of them. The leaf is the child's primary, so a reply for another sibling
        # needs the key it fired.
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

        The child's re-yield carries its new checkpoint and gate node id but no ``.frames``, so an updated frame
        (advanced checkpoint and node id, same ``tool_call_id``) is PREPENDED, or the walk would drop the in-flight
        child graph.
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
        """Resume this child graph with a completed child's result, through
        :func:`~primer.graph.invoke_graph.resume_invoke_graph`.

        Returns :class:`Reparked` on a fresh yield, else :class:`Completed` with a :class:`ToolResultPart` keyed by this
        frame's ``tool_call_id`` whose JSON ``output`` wraps the final text under ``"output"``.
        """
        from primer.model.chat import Message

        # This path carries no fired key and no leaf, so when several pending entries share ``node_tcid`` it cannot say
        # which one the result belongs to: it fails closed (the raise ends the walk; the agent path answers a
        # `continuation resume failed` tool result, the graph path fails the turn; no live path reaches it today)
        # instead of resuming whichever sibling the raw id met first.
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
        # No session or resolver, because nothing reaches this today: a child graph parks through
        # ``_build_pending_park_exception`` with ``frames == []``, so its GraphFrame is always the INNERMOST frame and
        # ``resume`` is called only on frames outside it. Reaching here would deliver a finished result as
        # ``agent_tool_result``.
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

    Returns a :class:`ToolResultPart`, or :class:`Reparked` when an approved tool's re-dispatch raises a fresh yield. An
    ``_approval`` leaf is re-run with ``bypass_approval=True`` only on ``approved``, otherwise a fail-closed error
    result; a ``via_call_tool`` park re-runs the INNER tool with its role checked again. Any other leaf runs the tool's
    resume hook, keyed by the leaf's own ``tool_call_id``, not the frame's.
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
            # A gate ``system__call_tool`` raised parks the INNER tool's bare name, which the subagent's manager cannot
            # route, so it re-runs through the session path's re-run, as this subagent with its inner role checked again
            # and nothing read from the stored park. Any pause parks the chain again, and this walk's re-park keeps
            # every frame.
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
