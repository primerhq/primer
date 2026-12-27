"""invoke_graph: run a target graph inside the current workspace session,
namespaced under the session's state, and return its output. Reuses the
subgraph machinery (a child WorkspaceGraphExecutor)."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from primer.common.log import redact_credentials
from primer.model.chat import Message, TextPart


#: A park stores each child graph's checkpoint inside its parent's, five lists and objects deeper per nested
#: invoke_graph, and pydantic refuses to store a value past 255. What is left over is for the session row around it.
_MAX_PARKED_DEPTH = 230


def _nesting(value: Any) -> int:
    """How many lists and objects deep ``value`` goes."""
    if isinstance(value, dict):
        value = value.values()
    elif not isinstance(value, list):
        return 0
    return 1 + max(map(_nesting, value), default=0)


#: A run's state folder is one file name (at most 255 bytes), and a nested run's name grows with every level.
_MAX_STATE_NAME_BYTES = 200


def child_state_name(parent_gsid: str, suffix: str) -> str:
    """The state folder of a child run, ``<parent>__<suffix>``; past what a file name holds, ``<root>__<digest>``."""
    name = f"{parent_gsid}__{suffix}"
    if len(name.encode()) <= _MAX_STATE_NAME_BYTES:
        return name
    return f"{parent_gsid.split('__', 1)[0]}__{hashlib.sha256(name.encode()).hexdigest()[:32]}"


class ChildGraphFailed(Exception):
    """The invoked child graph ended ``failed``: the invoking agent gets an ERROR result, not an empty output.

    Raised by :func:`run_invoke_graph` and :func:`resume_invoke_graph` for a child that did not park again. Each caller
    wraps :meth:`result_json`, the one body they all deliver. A refused approval has the shape of the agent session's
    own gate (``yield_runtime._resume_tool_approval``), so a model reads the same text wherever the gate sits; any other
    failure is ``{"error": <code>, "message", "node_id"}``.
    """

    def __init__(self, *, code: str, message: str, node_id: str | None, tool_name: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.node_id = node_id
        self.tool_name = tool_name

    @property
    def refused(self) -> bool:
        """True when the child failed because its approval gate was refused, timed out or was cancelled."""
        # The codes are read from the exception that produces them, so a new refusal kind cannot drift out of this set.
        from primer.graph.base import _ToolApprovalRejected

        return self.code in {
            _ToolApprovalRejected(kind=kind).ended_detail_code for kind in (None, "rejected", "timeout", "cancelled")
        }

    def result_json(self) -> str:
        if self.refused:
            return json.dumps({
                "rejected": True,
                "reason": self.message or "(no reason supplied)",
                "tool_name": self.tool_name or "unknown",
            })
        # The child's failure text is whatever its node's exception printed: it goes into the parent's tool result and
        # so into the model's context, the session record and an MCP answer. A refusal's reason, above, is what a person
        # typed; both consumers deliver the body as an ERROR result, so ``ToolResultPart`` masks the reason too when it
        # is credential-shaped.
        return json.dumps({"error": self.code, "message": redact_credentials(self.message), "node_id": self.node_id})


def failure_without_an_event(child: Any) -> ChildGraphFailed | None:
    """The failure of a child that ended ``failed`` without a ``_GraphErrorEvent``, else ``None``.

    The main loop yields no error event for a node failure without an ``ended_detail`` or for an edge that cannot be
    evaluated, and the caller would hand the agent an empty success. So this reads what the executor recorded: the edge
    failure's text, else the first failed node and its error. The code is ``_last_ended_detail``, else
    ``edge_config_error`` or ``node_failed``. A child that is not an executor is never a failure here.
    """
    from primer.model.graph import FAILED_ENDED_REASONS, NodeRuntimeStatus

    if getattr(child, "_last_ended_reason", None) not in FAILED_ENDED_REASONS:  # a capped run ends max_iterations_exceeded
        return None

    code = getattr(child, "_last_ended_detail", None)
    edge_text = getattr(child, "_last_failure_text", None)
    if edge_text:
        return ChildGraphFailed(code=code or "edge_config_error", message=edge_text, node_id=None)
    for node_id, state in (getattr(child, "_node_states", None) or {}).items():
        if getattr(state, "status", None) == NodeRuntimeStatus.FAILED:
            return ChildGraphFailed(code=code or "node_failed", message=getattr(state, "error", None) or f"node {node_id!r} failed", node_id=node_id)
    return ChildGraphFailed(code=code or "graph_failed", message="the child graph ended failed", node_id=None)


def _gated_tool_name(checkpoint: dict[str, Any] | None, node_id: str | None) -> str | None:
    """The tool the child's parked node was gating, as the approval park recorded it (``original_call``)."""
    for key in ("pending_toolcalls", "pending_agent_yields"):
        for entry in (checkpoint or {}).get(key) or []:
            if entry.get("node_id") != node_id:
                continue
            original = (entry.get("resume_metadata") or {}).get("original_call") or {}
            if original.get("name"):
                return original["name"]
    return None


@dataclass
class GraphInvocationServices:
    """Per-session services invoke_graph needs, built in the worker (where the
    resolvers / state_repo / workspace_session are in scope) and threaded to the
    tool handler via ToolContext.graph_services.

    build_child_executor(graph=..., gsid=...) constructs a child
    WorkspaceGraphExecutor sharing the session's state_repo + resolvers (the
    same construction _build_sub_executor uses), namespaced under ``gsid``.
    """

    resolve_graph: Callable[[str], Awaitable[Any]]
    build_child_executor: Callable[..., Awaitable[Any]]
    session_id: str
    workspace_id: str
    graph_session_id: str


async def run_invoke_graph(
    *,
    graph_id: str,
    graph_input: str,
    services: GraphInvocationServices,
    tool_call_id: str,
) -> str:
    """Run ``graph_id`` to completion inside the session and return its output text. The child's state is under
    :func:`child_state_name` of ``invoke_<run key>``: the call's run identity, or the provider's call id outside a graph
    node.

    A gate in the child raises a ``YieldToWorker`` with its OWN leaf. A :class:`~primer.worker.frames.GraphFrame` (the
    child's identity and checkpoint) goes on the yield's ``frames`` and the leaf is raised on unchanged, so the AGENT
    session parks and the resume walks back through ``GraphFrame.resume_leaf``. ``tool_call_id`` is the agent's
    invoke_graph call, ``node_tcid`` the child's parked node. A park nested too deep to be stored fails the call.

    The text is the End node's ``_GraphEndOutputEvent``, else the collected text deltas. A child that ends ``failed``
    raises :class:`ChildGraphFailed`: returning its output would hand the agent an empty success.
    """
    # Imported lazily: these runtime dataclasses live in primer.graph.base,
    # which pulls in jinja2 + jsonschema. Keeping the import local avoids
    # forcing that cost on importers of this thin module.
    from primer.graph.base import _GraphEndOutputEvent, _GraphErrorEvent
    from primer.model.yield_ import YieldToWorker

    from primer.graph._node_identity import current_node_run
    from primer.model.graph import _BeginNode
    from primer.workspace.session_factory import validate_graph_input

    graph = await services.resolve_graph(graph_id)
    # The child's Begin.input_schema gets the pre-check session create gives the same schema,
    # with the same helper and errors. The tool's ``input`` is a string, so it is read as JSON first (a child whose
    # Begin expects an object is invoked with the object JSON-encoded), and as the plain string when it is not JSON.
    begin = next(
        (n for n in (getattr(graph, "nodes", None) or []) if isinstance(n, _BeginNode)),
        None,
    )
    if begin is not None and begin.input_schema is not None:
        try:
            checked: Any = json.loads(graph_input)
        except (ValueError, RecursionError):  # not JSON (or nested past the parser): the string itself is checked
            checked = graph_input
        await validate_graph_input(checked, begin.input_schema)
    # The child's graph-session id is keyed by the run identity, never by the provider's tool call id alone: some
    # providers number the calls of each response, so a repeated id would hand one call's child session to another. A
    # reclaimed node execution derives the same key (the same child resumes), another execution another one. Node ids
    # carry no ``/``, so the replacement keeps keys distinct.
    node_run = current_node_run()
    bound_run_id: str | None = (
        node_run.next_call_run_id() if node_run is not None else None
    )
    call_key = (
        bound_run_id.replace("/", "_")
        if bound_run_id is not None
        else tool_call_id  # outside a graph node the caller's run is not known: keep the call-id-keyed subtree; the fresh run id below still forces a fresh run
    )
    sub_gsid = child_state_name(services.graph_session_id, f"invoke_{call_key}")
    child = await services.build_child_executor(graph=graph, gsid=sub_gsid)
    # The child's run identity: the node execution that makes the call plus the call's position in it, so a provider
    # that repeats ``call_0`` never hands one call's child to another, and a reclaimed node's same call resumes its
    # child. Outside a graph node the caller's run is not known here: the child gets an identity of its own and always
    # runs fresh. (A stub child without the hook is a test's.)
    bind_run_id = getattr(child, "bind_run_id", None)
    if bind_run_id is not None:
        bind_run_id(bound_run_id or f"invoke-{uuid.uuid4().hex}")

    end_text: str | None = None
    delta_buf: list[str] = []
    failure: _GraphErrorEvent | None = None
    try:
        async for ev in child.invoke(
            [Message(role="user", parts=[TextPart(text=graph_input)])]
        ):
            if isinstance(ev, _GraphErrorEvent):
                failure = failure or ev  # the first is the root failure
                continue
            if isinstance(ev, _GraphEndOutputEvent):
                end_text = ev.text
                continue
            if getattr(ev, "type", None) == "text-delta":
                delta = getattr(ev, "text", None)
                if delta:
                    delta_buf.append(delta)
    except YieldToWorker as child_yld:
        # Descend: push a GraphFrame onto the child yield's frame stack
        # (root-first) and re-raise the child's REAL leaf unchanged. The
        # worker then routes the park through the generic continuation walk.
        from primer.worker.frames import GraphFrame

        checkpoint = getattr(child_yld, "graph_checkpoint", None)
        if _nesting(checkpoint) > _MAX_PARKED_DEPTH:  # storing it would fail, and end the turn
            raise ChildGraphFailed(
                code="park_too_deep", node_id=None,
                message=f"graph {graph_id!r} has to wait (for a reply, an approval or an event), and a wait inside this many nested "
                        "invoke_graph calls cannot be stored (about 40 is the most); call it from a shallower level",
            ) from child_yld
        gf = GraphFrame(
            graph_id=graph_id,
            gsid=sub_gsid,
            checkpoint=checkpoint,
            # The AGENT's invoke_graph call id (caller-result id).
            tool_call_id=tool_call_id,
            # The CHILD graph's parked-node id (resumed_tcid).
            node_tcid=child_yld.tool_call_id,
        )
        child_yld.frames = [gf] + list(getattr(child_yld, "frames", []))
        raise

    if failure is not None:
        raise ChildGraphFailed(code=failure.code, message=failure.message, node_id=failure.node_id)
    unreported = failure_without_an_event(child)
    if unreported is not None:
        raise unreported
    if end_text is not None:
        return end_text
    return "".join(delta_buf)


async def resume_invoke_graph(
    *, child, checkpoint, payload, resumed_tcid=None, resumed_event_key=None, resumed_gate_id=None, agent_tool_result=None,
    resumed_agent_entry=None, resume_session_id=None, resolve_provider=None,
):
    """Resume a parked child graph from its checkpoint; returns ``(output_text, repark)``, one of them ``None``. A child
    that ends ``failed`` raises :class:`ChildGraphFailed`.

    * ``resumed_event_key`` is the key of the gate that was answered: siblings can share the raw ``resumed_tcid``.
    * ``resumed_gate_id`` is the gate the decision named, from the RAW wake (``payload`` no longer has it). Siblings can
      share
    the key too, and the approved call runs with the approval bypassed, so only THAT gate's entry is resumed.
    * ``resumed_agent_entry`` is the pending agent entry an outer continuation already resolved, so its result is not
      also
    given to a same-key sibling.
    * ``payload`` also reaches the child as ``toolcall_payload``: a value-yielding ``tool_call`` node takes the reply
      from
    it, and so does an agent node's own gate; a ToolCall node's approval gate ignores it.
    * ``resume_session_id`` and ``resolve_provider`` are for the ``ResumeContext`` of that node's resume hook.
    """
    from primer.graph.base import _GraphEndOutputEvent, _GraphErrorEvent, _ToolApprovalRejected
    from primer.model.yield_ import YieldToWorker
    from primer.worker.graph_resume import _decision_from_payload

    decision, reason, kind = _decision_from_payload(payload)
    if decision != "approved" and agent_tool_result is None:
        rejection_reason = reason or "rejected"

        async def _rejecting_dispatch(node, arguments, inner_call=None):
            raise _ToolApprovalRejected(rejection_reason, kind=kind)

        child._dispatch_toolcall_with_bypass = _rejecting_dispatch

    end_text = None
    delta_buf: list[str] = []
    repark = None
    failure: _GraphErrorEvent | None = None
    try:
        async for ev in child.resume_from_checkpoint(
            checkpoint, resumed_tcid=resumed_tcid, resumed_event_key=resumed_event_key,
            **({"resumed_gate_id": resumed_gate_id} if resumed_gate_id is not None else {}),     # only when the wake named one: a caller with no gate resumes exactly as before
            **({"resumed_agent_entry": resumed_agent_entry} if resumed_agent_entry is not None else {}),
            **({} if decision == "approved" else {"approved": False}),                           # the no-gate rule is for approvals: a timeout, a rejection or a cancel rejects what it selects
            agent_tool_result=agent_tool_result,
            toolcall_payload=payload,
            resume_session_id=resume_session_id,
            resolve_provider=resolve_provider,
        ):
            if isinstance(ev, _GraphErrorEvent):
                failure = failure or ev  # the first is the root failure
            elif isinstance(ev, _GraphEndOutputEvent):
                end_text = ev.text
            elif getattr(ev, "type", None) == "text-delta":
                d = getattr(ev, "text", None)
                if d:
                    delta_buf.append(d)
    except YieldToWorker as yld:
        repark = yld

    if failure is not None and repark is None:
        raise ChildGraphFailed(
            code=failure.code, message=failure.message, node_id=failure.node_id,
            tool_name=_gated_tool_name(checkpoint, failure.node_id),
        )
    if repark is None:
        unreported = failure_without_an_event(child)
        if unreported is not None:
            raise unreported
    out = end_text if end_text is not None else "".join(delta_buf)
    return out, repark
