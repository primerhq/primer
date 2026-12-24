"""Module-level value types and pure helpers for the graph executors.

Extracted from :mod:`primer.graph.base` so the executor module holds the
class machinery and this module holds the self-contained pieces: the
frozen result/event dataclasses, the executor control-flow exceptions,
the fan-out instance/drain bookkeeping, the pending-park records, and the
pure render/resolve helpers. Nothing here imports the executor, so it can
be imported freely (``primer.graph.base`` re-exports every public name for
back-compat).
"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from primer.common.log import redact_credentials
from primer.model.chat import Message
from primer.model.graph import (
    FanOutSpec,
    Graph,
    GraphContext,
    NodeOutput,
    _BeginNode,
    _EndNode,
    _FanInNode,
    _ToolCallNode,
)


if TYPE_CHECKING:
    from primer.model.chat import ToolResultPart


__all__ = [
    "_EndOutputResult",
    "_render_end_output",
    "_FanInOutputResult",
    "_render_fanin_output",
    "_ToolCallOutputResult",
    "_map_toolcall_result",
    "_resolve_toolcall_arguments",
    "_materialise_begin_output",
    "_resolve_initial_ready_node",
    "_GraphToolCallYield",
    "_ToolApprovalRejected",
    "_RoutingFailed",
    "_FanoutSourceInvalid",
    "_FanoutInstance",
    "_fanout_scope",
    "_FanoutDrainState",
    "_resolve_fanout_spec",
    "_GraphErrorEvent",
    "_GraphEndOutputEvent",
    "_GraphTransitionEvent",
    "_NodeDone",
    "_PendingToolCall",
    "_PendingAgentYield",
    "_PendingToolWait",
    "_ToolDispatchBarrier",
    "await_tool_dispatch_barrier",
]


@dataclass(frozen=True)
class _EndOutputResult:
    """Outcome of rendering an :class:`_EndNode`'s output_template.

    ``error_code`` is one of ``{None, "template_error", "end_output_invalid"}``
    matching spec §5.4. On success ``parsed`` is the parsed JSON object
    (dict only — non-dict schemas are accepted but ``parsed`` stays None
    because :class:`NodeOutput.parsed` is dict-typed).
    """

    text: str
    parsed: dict[str, Any] | None
    error_code: str | None
    error_message: str | None = None


async def _schema_violation(instance: Any, schema: dict[str, Any]) -> str | None:
    """Why ``instance`` does not satisfy a node's ``output_schema``, or ``None``.

    The schema is the graph author's and the instance is model or tool
    output, so its regex keywords are bounded (G6-4): the validation runs in
    a worker thread and its patterns through
    :mod:`primer.common.bounded_jsonschema` (at most 1000 characters, the
    ``regex`` engine releasing the GIL, one time budget). A pattern over the
    caps or a spent budget is a violation that says so, under the node's
    usual error code.
    """
    import jsonschema  # local import keeps base.py import cheap

    from primer.common.bounded_jsonschema import validate_bounded_off_loop
    from primer.common.user_regex import UserRegexError, UserRegexTimeout

    try:
        await validate_bounded_off_loop(instance, schema)
    except jsonschema.ValidationError as exc:
        return exc.message
    except UserRegexTimeout as exc:
        return (
            f"output_schema validation stopped: its patterns used their {exc.seconds:g} s matching budget "
            "(a pattern with overlapping or nested repeats, such as (a|aa)+, backtracks on long values)"
        )
    except UserRegexError as exc:
        return f"output_schema has a pattern that cannot be used: {exc}"
    return None


async def _render_end_output(end: "_EndNode", context: "GraphContext") -> _EndOutputResult:
    """Render End.output_template; if End.output_schema is set, parse + validate.

    Errors map to spec §5.4 codes:

    * Jinja error during render → ``template_error``
    * JSON parse failure when output_schema is set → ``end_output_invalid``
    * :class:`jsonschema.ValidationError` → ``end_output_invalid``
    """
    from primer.common.bounded_template import off_loop
    from primer.graph.template import render_template_safely

    if not end.output_template:
        return _EndOutputResult(text="", parsed=None, error_code=None)

    try:
        text = await off_loop(render_template_safely, end.output_template, context)
    except Exception as exc:  # noqa: BLE001 -- UndefinedError, TemplateSyntaxError, ...
        return _EndOutputResult(
            text="",
            parsed=None,
            error_code="template_error",
            error_message=str(exc),
        )

    if end.output_schema is None:
        return _EndOutputResult(text=text, parsed=None, error_code=None)

    try:
        parsed_obj = json.loads(text)
    except json.JSONDecodeError as exc:
        return _EndOutputResult(
            text=text,
            parsed=None,
            error_code="end_output_invalid",
            error_message=f"output is not JSON: {exc}",
        )

    violation = await _schema_violation(parsed_obj, end.output_schema)
    if violation is not None:
        return _EndOutputResult(
            text=text,
            parsed=None,
            error_code="end_output_invalid",
            error_message=violation,
        )

    if not isinstance(parsed_obj, dict):
        # Schema validates non-objects too; NodeOutput.parsed is dict-only.
        return _EndOutputResult(text=text, parsed=None, error_code=None)
    return _EndOutputResult(text=text, parsed=parsed_obj, error_code=None)


@dataclass(frozen=True)
class _FanInOutputResult:
    """Outcome of rendering a :class:`_FanInNode`'s aggregate_template.

    Spec B §2.2 — mirrors :class:`_EndOutputResult` so the executor can use
    the same error-code surface (``template_error`` / ``end_output_invalid``)
    for both End-node and FanIn-node failures.
    """

    text: str
    parsed: dict[str, Any] | None
    error_code: str | None
    error_message: str | None = None


async def _render_fanin_output(
    fanin: "_FanInNode", context: "GraphContext"
) -> _FanInOutputResult:
    """Render FanIn.aggregate_template + validate optional output_schema.

    Mirrors :func:`_render_end_output` (Spec A §5.4) — failures map to:

    * Jinja error during render → ``template_error``
    * JSON parse failure when output_schema is set → ``end_output_invalid``
    * :class:`jsonschema.ValidationError` → ``end_output_invalid``
    """
    from primer.common.bounded_template import off_loop
    from primer.graph.template import render_template_safely

    if not fanin.aggregate_template:
        return _FanInOutputResult(text="", parsed=None, error_code=None)

    try:
        text = await off_loop(render_template_safely, fanin.aggregate_template, context)
    except Exception as exc:  # noqa: BLE001 — UndefinedError, TemplateSyntaxError, ...
        return _FanInOutputResult(
            text="",
            parsed=None,
            error_code="template_error",
            error_message=str(exc),
        )

    if fanin.output_schema is None:
        return _FanInOutputResult(text=text, parsed=None, error_code=None)

    try:
        parsed_obj = json.loads(text)
    except json.JSONDecodeError as exc:
        return _FanInOutputResult(
            text=text,
            parsed=None,
            error_code="end_output_invalid",
            error_message=f"output is not JSON: {exc}",
        )

    violation = await _schema_violation(parsed_obj, fanin.output_schema)
    if violation is not None:
        return _FanInOutputResult(
            text=text,
            parsed=None,
            error_code="end_output_invalid",
            error_message=violation,
        )

    if not isinstance(parsed_obj, dict):
        return _FanInOutputResult(text=text, parsed=None, error_code=None)
    return _FanInOutputResult(text=text, parsed=parsed_obj, error_code=None)


@dataclass(frozen=True)
class _ToolCallOutputResult:
    """Outcome of mapping a :class:`ToolResultPart` into a :class:`NodeOutput`.

    Spec B §2.3 step 4 — mirrors :class:`_EndOutputResult` /
    :class:`_FanInOutputResult` so the executor can use the same error-code
    surface (``tool_output_invalid``) for ToolCall-node output validation.
    """

    text: str
    parsed: dict[str, Any] | None
    error_code: str | None
    error_message: str | None = None


async def _map_toolcall_result(
    result: "ToolResultPart",
    *,
    output_schema: dict[str, Any] | None,
) -> _ToolCallOutputResult:
    """Map a :class:`ToolResultPart` into a NodeOutput-ish result.

    Spec B §2.3 step 4:

    * ``text = result.output`` always.
    * An error RESULT (``result.error``) is a failed call, the same as a tool
      that raised: ``error_code='tool_execution_failed'`` with the tool's own
      output as ``error_message``. Decided before ``output_schema`` is looked
      at (an error envelope is neither valid nor "invalid" output), and for
      every path that maps a tool result (live dispatch, the approved
      re-dispatch on resume, a value-yielding tool's resume hook), so they
      cannot disagree (01a10b50).
    * When ``output_schema`` is set, parse ``text`` as JSON and validate
      against the schema; on parse / validation failure, return
      ``error_code='tool_output_invalid'``.
    * When the parsed JSON is not a dict, ``parsed`` stays ``None`` because
      :class:`NodeOutput.parsed` is dict-typed; validation against non-object
      schemas still succeeds (no ``error_code``).
    """
    text = result.output
    if result.error:
        return _ToolCallOutputResult(
            text=text, parsed=None, error_code="tool_execution_failed", error_message=text,
        )
    if output_schema is None:
        return _ToolCallOutputResult(text=text, parsed=None, error_code=None)

    try:
        parsed_obj = json.loads(text)
    except json.JSONDecodeError as exc:
        return _ToolCallOutputResult(
            text=text,
            parsed=None,
            error_code="tool_output_invalid",
            error_message=f"output is not JSON: {exc}",
        )

    violation = await _schema_violation(parsed_obj, output_schema)
    if violation is not None:
        return _ToolCallOutputResult(
            text=text,
            parsed=None,
            error_code="tool_output_invalid",
            error_message=violation,
        )

    if not isinstance(parsed_obj, dict):
        # Schema validates non-objects too; NodeOutput.parsed is dict-only.
        return _ToolCallOutputResult(text=text, parsed=None, error_code=None)
    return _ToolCallOutputResult(text=text, parsed=parsed_obj, error_code=None)


def _is_value_yield_toolcall(entry: "_PendingToolCall") -> bool:
    """True when a pending tool_call node suspended on a **value-yielding**
    tool (e.g. ``ask_user``) rather than on an approval gate.

    A value-yielding tool's node RESULT is the operator's reply, so on resume
    the executor runs the tool's resume hook on the operator payload instead of
    re-dispatching the call with ``bypass_approval=True`` (the approval-gate
    path). The discriminator is the bare ``tool_name`` the tool stamped onto
    its :class:`~primer.model.yield_.Yielded` at suspend time:

    * ``"_approval"`` (or ``None`` for a legacy park) -> approval gate.
    * anything with a registered resume hook -> value-yield.

    ``None`` (a park written before ``tool_name`` was captured) falls through
    to the approval path so old checkpoints keep their original behaviour.
    """
    name = entry.tool_name
    if not name or name == "_approval":
        return False
    from primer.worker.yield_resume_registry import has_resume_hook

    return has_resume_hook(name)


def _approved_inner_call(entry: "_PendingToolCall", node: "_ToolCallNode") -> dict[str, Any] | None:
    """The call an approval park gates, when it is NOT the node's own call (ticket 01a1247f-b4de).

    The manager gates the node's own call, and that park's ``original_call`` is the call the node dispatched. A tool that runs a gated tool through the
    manager, and the ``call_tool`` meta-tool (which gates the tool it was asked to run against that tool's own policy), raise a gate from INSIDE the
    dispatch, and that park's ``original_call`` is the INNER call (``call_tool`` also stamps ``via_call_tool``, the toolset that owns it). Approving it
    means running that inner call: re-dispatching the node's own tool with ``bypass_approval=True`` skips only the node's own gate, so the inner gate fired
    again under a new id and the node never completed. Returns ``{"name", "arguments", "via_call_tool"}`` for such a park and ``None`` for the node's own
    gate, a value-yielding tool, and a park written before ``original_call`` was recorded (all of which keep re-dispatching the node's own call).
    """
    if _is_value_yield_toolcall(entry):
        return None
    meta = entry.resume_metadata or {}
    original = meta.get("original_call")
    if not isinstance(original, dict) or not original.get("name"):
        return None
    via = meta.get("via_call_tool")
    arguments = original.get("arguments") or {}
    if not isinstance(arguments, dict) or (via is not None and not isinstance(via, dict)):
        return None                       # a park whose recorded call cannot be read is the node's own, as before the call was recorded
    if via is None and original["name"] == node.tool_id and arguments == (entry.arguments or {}):
        return None
    return {"name": str(original["name"]), "arguments": dict(arguments), "via_call_tool": via}


async def _resume_value_yield_toolcall(
    *,
    tool_name: str,
    resume_metadata: dict[str, Any],
    tool_call_id: str,
    payload: "dict[str, Any] | Any",
    session_id: str | None = None,
    resolve_provider: "Callable[[str], Awaitable[Any]] | None" = None,
) -> "ToolResultPart":
    """Run a value-yielding tool's resume hook and shape a ToolResultPart.

    Mirrors :meth:`primer.worker.pool.WorkerPool._graph_agent_tool_result`
    for an agent-node ask_user yield, but for a **tool_call** node: the hook
    turns the operator payload (``{"response": ...}``) / timeout / cancel into
    the tool result the node's downstream consumers read via ``nodes.<id>.text``.

    ``session_id`` and ``resolve_provider`` fill the hook's
    :class:`~primer.worker.yield_resume_registry.ResumeContext` exactly as the
    agent-session and agent-node resumes do. The executor does not supply them:
    at top level the worker builds ``WorkspaceGraphExecutor`` with
    ``graph_session_id=session.id``, but that attribute exists only on
    ``WorkspaceGraphExecutor``, not on the base class that owns
    ``resume_from_checkpoint``, and a sub-executor gets a derived
    ``<gsid>__<node>`` id. So the worker that drives the resume passes the
    session id explicitly, with the registry's resolver, to
    ``resume_from_checkpoint``. ``GraphFrame.resume_leaf`` does the same for a
    node inside an invoked child graph, from its ``InvocationServices``; a
    caller with no session or registry (a direct test) leaves both ``None`` and
    a hook that needs one must say so.
    """
    from primer.model.chat import ToolResultPart
    from primer.worker.yield_resume_registry import ResumeContext, get_resume_hook

    hook = get_resume_hook(tool_name)
    hook_result = hook(
        resume_metadata or {},
        payload,
        ResumeContext(
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            session_id=session_id,
            resolve_provider=resolve_provider,
        ),
    )
    # A python toolset's hook is async (it awaits ``ctx.resolve_provider``).
    if asyncio.iscoroutine(hook_result):
        hook_result = await hook_result
    return ToolResultPart(
        id=tool_call_id,
        output=hook_result.output,
        error=hook_result.is_error,
    )


def _resolve_toolcall_arguments(
    node: "_ToolCallNode",
    context: "GraphContext",
    *,
    extra_scope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve a ToolCallNode's arguments against the GraphContext.

    Spec B §2.3 step 1:

    * When ``arguments_template`` is set: render it as Jinja, parse as JSON,
      return the dict. JSON parse failure raises :class:`ValueError` (caller
      maps it to ``ended_detail='template_error'``).
    * Otherwise: walk ``arguments`` recursively. Any string leaf is rendered
      as a Jinja template against GraphContext; non-string leaves pass through
      unchanged.

    ``extra_scope`` carries the per-fan-out-instance vars (``fanout_index``,
    ``fanout_item``) when this ToolCall node is a fan-out target (Spec B §2.1).
    Without it, a ``map``/``broadcast`` ToolCall target referencing
    ``{{ fanout_item.* }}`` would hit ``StrictUndefined`` and fail every
    instance with ``template_error`` (mirrors the agent/subgraph node paths,
    which already thread ``extra_scope``).
    """
    from primer.graph.template import render_template_safely

    if node.arguments_template:
        text = render_template_safely(
            node.arguments_template, context, extra_scope=extra_scope
        )
        try:
            result = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"arguments_template did not render to valid JSON: {exc}"
            ) from exc
        if not isinstance(result, dict):
            raise ValueError(
                "arguments_template must render to a JSON object"
            )
        return result

    def _walk(value: Any) -> Any:
        if isinstance(value, str):
            return render_template_safely(
                value, context, extra_scope=extra_scope
            )
        if isinstance(value, dict):
            return {k: _walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [_walk(v) for v in value]
        return value

    return {k: _walk(v) for k, v in node.arguments.items()}


def _materialise_begin_output(
    graph_input: Any,
    initial_messages: list[Message],
) -> NodeOutput:
    """Build the :class:`NodeOutput` for the Begin node.

    Spec §2.1 — Begin is a pure data-shaping node:

    * dict input → ``text`` = JSON, ``parsed`` = the dict
    * str input → ``text`` = the string, ``parsed`` = ``None``
    * list[Message] / None → ``text`` = concatenated text parts,
      ``parsed`` = ``None``

    ``history`` is the message-rendered version of the input.
    """
    if isinstance(graph_input, dict):
        return NodeOutput(
            text=json.dumps(graph_input, ensure_ascii=False),
            parsed=graph_input,
            history=initial_messages,
            iteration=0,
        )
    if isinstance(graph_input, str):
        return NodeOutput(
            text=graph_input,
            parsed=None,
            history=initial_messages,
            iteration=0,
        )
    # list[Message] or None — concatenate text parts.
    parts: list[str] = []
    for msg in initial_messages:
        for part in getattr(msg, "parts", []):
            t = getattr(part, "text", None)
            if isinstance(t, str):
                parts.append(t)
    return NodeOutput(
        text="\n".join(parts),
        parsed=None,
        history=initial_messages,
        iteration=0,
    )


def _resolve_initial_ready_node(graph: "Graph") -> str:
    """Return the id of the unique :class:`_BeginNode` that seeds the
    executor's initial ready set.

    Graph *creation* now permits empty / partial drafts (runnability is
    enforced at session-start via :meth:`Graph.assert_runnable`). This is
    defence in depth for the executor: if an unrunnable graph reaches
    ``invoke`` anyway (e.g. a bypassed session-start check, or a graph
    built via ``Graph.model_construct``), surface the same clear,
    enumerated runnability error rather than a bare mid-run ``ValueError``
    (or an ``IndexError`` on ``begins[0]`` for an empty graph).
    """
    begins = [n for n in graph.nodes if isinstance(n, _BeginNode)]
    if len(begins) != 1:
        # Route through the shared runnability check so the caller gets the
        # clear, enumerated message (empty graph / wrong Begin count / …)
        # instead of a bare mid-run ValueError or an IndexError on
        # ``begins[0]``. assert_runnable always raises when the Begin count
        # is wrong; the explicit raise below is an unreachable safety net.
        graph.assert_runnable()
        raise ValueError(
            f"graph {graph.id!r} must have exactly one Begin node; got {len(begins)}"
        )
    return begins[0].id


class _GraphToolCallYield(Exception):
    """Raised by ``_dispatch_toolcall`` to signal mid-graph approval yield.

    Spec B §2.3 step 3 — Phase 6 wires the executor to checkpoint state
    and re-raise this up through dispatch so the session transitions to
    ``WAITING``. Phase 3 catches it and fails the node so users get a
    clear "approval-yielding not yet enabled" signal during the interim
    rather than a silent hang.
    """


class _ToolApprovalRejected(Exception):
    """Raised on the resume path when the operator rejected the approval.

    Spec B §4.8 / Phase 6 Task 6.4 — the synthetic exception the resume
    drain catches and translates into a node-level failure. The worker's
    resume hook (or a test stub for the storage-backed executor) raises
    this when it sees a ``rejected`` / ``cancelled`` / ``timeout``
    decision on the parked-state event, instead of re-dispatching the
    original tool.

    01a08be8: a deliberate human "no", an approval timeout, and a
    cancellation used to be indistinguishable once this exception was
    raised - the catch site had only ``reason`` (freeform prose) to work
    with, so every case stamped the same ``ended_detail=
    "tool_execution_failed"`` a genuine tool crash would also produce.
    ``kind`` carries the structured distinction through; ``reason``
    keeps meaning exactly what it always did (the human-readable text
    that survives into ``NodeOutput.error`` / ``_GraphErrorEvent.message``
    via ``str(exc)``, untouched by this change).
    """

    def __init__(
        self,
        reason: str | None = None,
        *,
        tool_call_id: str | None = None,
        kind: Literal["rejected", "timeout", "cancelled"] | None = None,
    ) -> None:
        super().__init__(reason or "tool approval rejected")
        self.reason = reason
        self.tool_call_id = tool_call_id
        self.kind = kind

    @property
    def ended_detail_code(self) -> str:
        """Structured terminal-state code for the catch site to consult.

        Mirrors :attr:`primer.model.chat.TurnStreamFailure.ended_detail_code`
        (same shape, same reason: a caught exception resolves its own
        code via a property with a safe fallback, instead of the catch
        site hardcoding one string for every case it might see).
        ``kind=None`` — an explicit rejection, or a caller not yet
        updated to pass ``kind`` — falls back to the same
        ``"tool_approval_rejected"`` an explicit rejection produces, not
        to the generic tool-crash code; a raiser that doesn't say why
        is assumed to mean "no", the fail-closed reading, not "crashed".
        """
        return {
            "timeout": "tool_approval_timeout",
            "cancelled": "tool_approval_cancelled",
        }.get(self.kind, "tool_approval_rejected")


class _RoutingFailed(Exception):
    """Raised when a conditional edge matches no branch and has no default.

    Carries the source node id so the executor's outer loop can emit a
    :class:`_GraphErrorEvent` with ``code='routing_failed'`` and the
    right ``node_id`` payload (spec §5.4).
    """

    def __init__(self, source_node_id: str, message: str) -> None:
        super().__init__(message)
        self.source_node_id = source_node_id


class _FanoutSourceInvalid(Exception):
    """Raised when a FanOutSpec(kind='map') source path doesn't resolve to a list.

    Caught by the executor's outer loop and translated to
    ``ended_detail="fanout_source_invalid"`` per Spec B §1.4.
    """

    def __init__(self, source_node_id: str, source_path: str, reason: str) -> None:
        self.source_node_id = source_node_id
        self.source_path = source_path
        self.reason = reason
        super().__init__(
            f"FanOut map source {source_node_id!r}.{source_path!r}: {reason}"
        )


@dataclass(frozen=True)
class _FanoutInstance:
    """One synthesized instance produced by a FanOutSpec.

    The executor dispatches one instance per row, recording each
    completed NodeOutput at ``GraphContext.nodes[synthesized_id]`` and
    accumulating the aggregator list at ``GraphContext.nodes[target_node_id]``.
    """

    synthesized_id: str            # e.g. "worker[2]" (broadcast/map) or "b" (tee)
    target_node_id: str            # the underlying node definition
    fanout_index: int | None       # None for tee
    fanout_item: Any               # FanOut's NodeOutput for broadcast/tee; list element for map


def _fanout_scope(instance: "_FanoutInstance | None") -> dict[str, Any] | None:
    """The extra Jinja scope a fan-out instance renders its ``input_template`` against.

    ``None`` for an ordinary node (no extra names). ONE definition for both renders of that
    template: the first dispatch (``_stream_node``) and a parked instance's resume
    (``_resume_agent_node``), which re-renders it because the resume rebuilds the node's user
    message from the template. Two copies could disagree about ``fanout_index`` and
    ``fanout_item``, and a resume that lacks them fails the node on the undefined name (or,
    where the template has a default, quietly hands the model a different prompt).
    """
    if instance is None:
        return None
    return {"fanout_index": instance.fanout_index, "fanout_item": instance.fanout_item}


@dataclass
class _FanoutDrainState:
    """Per-(FanOut, target) drain bookkeeping for non-fail_fast modes.

    Spec B §1.4 / §2.5:

    * ``drain_then_fail`` — once every instance for ``target_node_id`` has
      reported (success or failure), terminate the graph ``failed`` with
      ``ended_detail='fanin_upstream_failed'``.
    * ``collect`` — stamp failed instances' ``NodeOutput.error`` /
      ``ended_detail`` and let the graph continue; downstream FanIn templates
      branch on ``n.error``.
    """

    on_failure: str   # "fail_fast" | "drain_then_fail" | "collect"
    fanout_node_id: str
    target_node_id: str
    expected_count: int
    completed_count: int = 0
    any_failed: bool = False
    first_failure: tuple[str, str] | None = None  # (synthesized_id, ended_detail)


# AG-M24 (lead ruling D7): the most copies one fan-out spec may start; a wider broadcast or map fails ``fanout_source_invalid``
# before any copy runs. Set by PRIMER_MAX_FANOUT_INSTANCES (read at import, like PRIMER_MAX_INVOCATION_DEPTH).
MAX_FANOUT_INSTANCES = int(os.environ.get("PRIMER_MAX_FANOUT_INSTANCES", "1000"))


def _over_cap(n: int) -> str | None:
    return f"{n} copies exceed the fan-out cap of {MAX_FANOUT_INSTANCES}" if n > MAX_FANOUT_INSTANCES else None


def _resolve_fanout_spec(
    spec: "FanOutSpec",
    context: "GraphContext",
    fanout_output: "NodeOutput",
) -> list[_FanoutInstance]:
    """Walk one FanOutSpec into the list of instances to dispatch.

    Spec B §2.1:
    - broadcast → N instances of ``target_node_id`` named ``target[i]``.
    - tee → one instance per id in ``target_node_ids`` (no synthesized
      index — instance id == target id).
    - map → one instance per element of the source list at
      ``source_node_id.parsed.<source_path>``; raises
      :class:`_FanoutSourceInvalid` when the path doesn't resolve or
      doesn't land on a list.
    """
    from primer.graph.router import _resolve_path

    if spec.kind == "broadcast":
        target = spec.target_node_id or ""
        n = spec.count or 0
        if (why := _over_cap(n)) is not None:
            raise _FanoutSourceInvalid(target, "count", why)
        return [
            _FanoutInstance(
                synthesized_id=f"{target}[{i}]",
                target_node_id=target,
                fanout_index=i,
                fanout_item=fanout_output,
            )
            for i in range(n)
        ]
    if spec.kind == "tee":
        return [
            _FanoutInstance(
                synthesized_id=tid,
                target_node_id=tid,
                fanout_index=None,
                fanout_item=fanout_output,
            )
            for tid in (spec.target_node_ids or [])
        ]
    # map
    source_node_id = spec.source_node_id or ""
    source_path = spec.source_path or ""
    source_node = context.nodes.get(source_node_id)
    if source_node is None or isinstance(source_node, list):
        raise _FanoutSourceInvalid(
            source_node_id, source_path,
            "source node has no parsed output (or is a fan-out target)",
        )
    parsed = source_node.parsed
    if parsed is None:
        raise _FanoutSourceInvalid(
            source_node_id, source_path,
            "source node has no parsed output",
        )
    found, value = _resolve_path(parsed, source_path)
    if not found:
        raise _FanoutSourceInvalid(
            source_node_id, source_path,
            "path did not resolve",
        )
    if not isinstance(value, list):
        raise _FanoutSourceInvalid(
            source_node_id, source_path,
            f"resolved to non-list value (type={type(value).__name__})",
        )
    if (why := _over_cap(len(value))) is not None:
        raise _FanoutSourceInvalid(source_node_id, source_path, why)
    target = spec.target_node_id or ""
    return [
        _FanoutInstance(
            synthesized_id=f"{target}[{i}]",
            target_node_id=target,
            fanout_index=i,
            fanout_item=item,
        )
        for i, item in enumerate(value)
    ]


@dataclass(frozen=True)
class _GraphErrorEvent:
    """Terminal error event yielded immediately before the graph ends ``failed``.

    Spec §5.4. The workspace executor translates this into a
    ``SessionMessageRecord(kind=error, payload=...)`` on the session
    log; the storage-backed executor leaves it on the stream for taps
    to consume.
    """

    code: str
    message: str
    node_id: str | None
    path: str | None = None

    def __post_init__(self) -> None:
        # The message is a node's raw failure text (an exception's, a schema error quoting the value, a routing error quoting its input) and becomes the
        # session's ERROR record. Masked where it is built, so every site that yields one is covered, and so is a ChildGraphFailed's message (#678).
        object.__setattr__(self, "message", redact_credentials(self.message))


@dataclass(frozen=True)
class _GraphEndOutputEvent:
    """End-node output event yielded immediately after End fires successfully.

    Spec §4.4 / §2.2. Carries the rendered ``text``, optional ``parsed``
    JSON object, and the End node's id. The session-layer translator
    converts this into a ``SessionMessageRecord(kind=assistant_token,
    payload={text, parsed, end_node_id})`` so the session detail page's
    WS stream surfaces the graph's final output the same way an agent's
    final assistant turn does. The graph's terminal ``done`` is not on this
    stream: the writers append it after the stream ends (session dispatch's
    clean completion, the graph resume coordinator; ``primer.session.graph_end``).
    """

    text: str
    parsed: dict[str, Any] | None
    end_node_id: str
    # True on an End output a PARENT graph forwarded from a subgraph it ran: it still reaches the taps and the
    # transcript, but it is not the run's result (that is the TOP-LEVEL End's output).
    nested: bool = False


@dataclass(frozen=True)
class _GraphTransitionEvent:
    """Node-lifecycle transition event yielded at node ENTER and EXIT.

    Spec §2.6 / plan Task 3.1. The superstep loop yields one of these the
    moment a node is marked RUNNING (``phase='enter'``, ``status=None``) and
    one the moment its ``_NodeDone`` lands (``phase='exit'``, ``status`` is
    ``'completed'`` on success or ``'failed'`` on error). The session-layer
    translator (:func:`primer.session.persistence.translate_stream_event`)
    converts each into a ``SessionMessageRecord(kind=graph_transition,
    payload={node_id, node_kind, phase, status})`` which flows through the
    existing tap unchanged (``record_to_tap_event`` maps it 1:1 onto
    :attr:`primer.tap.event.TapEventClass.GRAPH_TRANSITION`).

    Suspended nodes (an approval-yield park) do NOT emit an exit transition —
    they are parked, not done; the matching exit lands on the resume path.
    """

    node_id: str
    node_kind: str
    phase: str  # "enter" | "exit"
    status: str | None = None  # populated on exit: "completed" | "failed"


class _NodeDone:
    """Sentinel posted to the merge queue when a node finishes streaming."""

    __slots__ = ("node_id", "output", "error", "ended_detail", "suspended")

    def __init__(
        self,
        *,
        node_id: str,
        output: NodeOutput | None,
        error: BaseException | str | None,
        ended_detail: str | None = None,
        suspended: bool = False,
    ) -> None:
        self.node_id = node_id
        self.output = output
        self.error = error
        self.ended_detail = ended_detail
        # Spec B §2.3 step 3 / Phase 6 — when ``True``, the node yielded
        # for approval and is suspended pending operator decision. The
        # outer loop must NOT mark it ENDED/FAILED, nor record output;
        # the executor tracks it via ``_pending_toolcalls`` and resumes
        # via :meth:`_BaseGraphExecutor.resume_from_checkpoint`.
        self.suspended = suspended


class _ToolDispatchBarrier:
    """Sentinel posted to the merge queue to await FIFO drain-through.

    01a0518b (seam-split A-graph surface). The graph twin of the
    chat/workspace surface's "no wait needed" pull-chain guarantee
    (primer.session.persistence._CoalesceState.tool_call_record_seq): a
    node's own tool-dispatch code needs to know that every StreamEvent it
    already pushed onto this SAME queue (in particular its own
    ToolCallStart/ToolCallEnd) has been drained AND translated+appended by
    the consumer (dispatch.py's translate_stream_event + append) before it
    reads back their assigned seqs from coalesce state. Unlike the
    chat/workspace surface, ``queue.put`` here never suspends (unbounded
    queue), so a node's own task races ahead of the drainer with nothing
    to make it wait — this sentinel is that wait.

    Posted via :func:`await_tool_dispatch_barrier`, which does the
    put-then-await; resolved by :meth:`_BaseGraphExecutor._run_superstep_loop`
    the INSTANT it is dequeued, never yielded further (it isn't a
    StreamEvent). That resolution point is deliberate, not incidental:
    ``_run_superstep_loop``'s ``while`` loop only re-enters ``queue.get()``
    for item N once item N-1's own ``yield`` has been RESUMED by the
    consumer chain — and that resume only happens after ``execute()``'s
    ``yield`` and, above that, dispatch.py's ``async for`` loop body
    (translate_stream_event + append) for item N-1 has already run to
    completion (async generators execute in the caller's task; a `yield`
    only unsuspends on the next `.__anext__()`). So dequeuing THIS sentinel
    is itself proof every item enqueued before it — on any producer task
    sharing this queue, not just the one that posted the barrier — has
    already round-tripped through dispatch.py's translate+append. Resolving
    later (e.g. deferred to the NEXT drained item) would also satisfy that
    guarantee; resolving earlier (e.g. before this item is even dequeued)
    would not.

    A CHILD executor (a subgraph node's graph) is the exception that proves
    the rule: its queue's consumer is the parent's ``_stream_subgraph_node``,
    which only ``queue.put()``s what it receives, so dequeuing the sentinel
    there proves the events reached the PARENT's queue, not that dispatch
    wrote them. The child's drainer therefore first awaits a barrier on the
    parent's queue (``bind_parent_dispatch_barrier``; the parent's drainer
    resolves it, after its own parent's if it is a child too), then resolves
    the node's. The child's drainer runs in the parent's node task and the
    parent's drainer is independent of it, so the chain cannot deadlock; a
    close or cancel reaches the waiting node through the same task tree.
    """

    __slots__ = ("future",)

    def __init__(self, future: "asyncio.Future[None]") -> None:
        self.future = future


async def await_tool_dispatch_barrier(
    queue: "asyncio.Queue[Any]",
) -> None:
    """Post a :class:`_ToolDispatchBarrier` onto ``queue`` and await it.

    Building block for the eventual seam-split dispatch (01a0518b) on the
    graph surface: call this after enqueuing a batch's ToolCallStart/
    ToolCallEnd events and before reading their seqs back out of coalesce
    state, so the drainer has necessarily already translated+appended them
    by the time this returns. Yields the event loop while waiting (the
    ``await`` on the future), which is what lets the independent drainer
    task actually run — see the ``_ToolDispatchBarrier`` docstring for why
    that independence is what makes this safe rather than a deadlock.
    """
    future: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
    await queue.put(_ToolDispatchBarrier(future=future))
    await future


@dataclass(frozen=True)
class _PendingToolCall:
    """One ToolCall node suspended on an approval yield.

    Spec B §2.3 step 3 / Phase 6. Captured at the moment the executor
    sees :class:`YieldToWorker` bubble up from ``_dispatch_toolcall``;
    persisted into the checkpoint payload so a resumed executor can
    re-dispatch the same call with ``bypass_approval=True``.

    Attributes
    ----------
    node_id
        The graph node id (or synthesized fan-out instance id) that
        suspended. Used by :meth:`resume_from_checkpoint` to look up
        the underlying ``_ToolCallNode`` definition.
    tool_call_id
        Stable id of the parked tool invocation. Mirrors the same
        field on agent-side yielding tools so the worker's parked
        state shape is identical.
    parked_event_key
        Routing key the operator publishes on to wake the park —
        ``tool_approval:<session_id>:<tool_call_id>`` by convention.
    arguments
        The arguments dict resolved at original-dispatch time.
        Replaying with the same dict + ``bypass_approval=True`` keeps
        the resumed call semantically identical to a freshly-approved
        first dispatch.
    tool_name
        The bare name the underlying tool stamped onto its
        :class:`~primer.model.yield_.Yielded` when it suspended. For an
        approval gate this is ``"_approval"`` (re-dispatch with bypass on
        resume). For a **value-yielding** tool (``"ask_user"``) the node's
        result IS the operator's reply, so the resume path runs the tool's
        resume hook on the operator payload rather than re-dispatching.
        ``None`` for a legacy park written before this field existed; the
        resume path treats ``None`` as the bypass-re-dispatch (approval)
        case so old parks keep their byte-identical behaviour.
    resume_metadata
        The ``Yielded.resume_metadata`` the underlying tool stamped (e.g.
        ask_user's ``prompt`` / ``response_schema`` / ``tool_call_id``).
        Surfaced to the channel/REST ask_user prompt + handed to the
        resume hook. For an approval gate it is the gate's own stamps (``policy_id``,
        ``approval_type``, ``gate_reason``, ``approvers``, ``gate_id``, ``preview``) and the
        call the gate gates, ``original_call``: the node's own call for the node's own gate, the
        INNER call for a gate raised inside the node's dispatch, which ``via_call_tool`` marks
        when ``call_tool`` raised it. The resume READS ``original_call`` and ``via_call_tool``
        (``_approved_inner_call``) to decide what approving runs, and the projections the
        operator sees (``_project_gated_call``) are built from them.
    scoped_tool_call_id
        01a0690a: the SCOPED id (``node:tool:turn_no:seq``) the durable
        TOOL_CALL record this park will eventually be answered by was
        minted with (dispatch.py's coalesce_state, via the live path's
        ``_GraphNodeEvent`` unwrap) -- distinct from ``tool_call_id``
        above, the raw provider id. Stashed once, at the original park
        (dispatch.py's ``except YieldToWorker`` catch); every repark
        carries it forward unchanged (mirrors ``ParkedState.
        scoped_tool_call_id`` for the agent path, 0b4e8bfc). ``None``
        for a checkpoint written before this field existed, or if the
        mint lookup missed (defensive) -- the resume write falls back
        to the raw id in that case.
    row_call_id
        01a11faa: the id of the ``tool_call`` ROW the node wrote before it ran the tool (the call id of the first dispatch), or ``None`` for a park written before nodes wrote one (that
        node has no row to answer, and is not answered). It differs from ``tool_call_id`` once a second gate is raised inside the approved dispatch: that dispatch runs under a fresh call id
        (a gate's event key is built from it, and a reply that names an id selects the gate by it), so the gate's id is the new one and the row stays under this one. The answer, the scoped-id
        stash and the resume's seeding of the drain all go by this id.
    """

    node_id: str
    tool_call_id: str
    parked_event_key: str
    arguments: dict[str, Any]
    tool_name: str | None = None
    resume_metadata: dict[str, Any] = field(default_factory=dict)
    scoped_tool_call_id: str | None = None
    row_call_id: str | None = None
    # GR-4: when the wait ends (ISO-8601, UTC; ``primer.model.yield_.wait_deadline``), stamped as the node parks. None for an entry
    # restored from a checkpoint written before entries carried one: the next park stamps the cap from then.
    deadline: str | None = None


@dataclass
class _PendingAgentYield:
    """One agent node suspended on a yielding tool (ask_user) or an
    approval gate mid-superstep.

    Captured when :class:`YieldToWorker` bubbles up from
    ``_stream_agent_node``; persisted into the checkpoint so a resumed
    executor can rebuild the node's turn and continue it with the
    human's answer / decision injected as the tool result.

    ``frames`` / ``leaf`` are the unified nested-yield extension: when the
    node's agent turn yielded from INSIDE a nested ``system__invoke_agent``
    (or ``invoke_graph``) invocation, the in-flight subagent chain is carried
    here (root-first JSON-able frames + the deeper leaf yield). Both stay
    EMPTY / ``None`` for the ordinary single-event park (the node's own
    ask_user / approval gate), so that path is byte-identical. On resume the
    worker runs the continuation walk over ``frames`` + ``leaf`` to unwind the
    subagent before delivering the result into this node.
    """

    node_id: str
    tool_call_id: str
    event_key: str
    tool_name: str               # "ask_user" or "_approval"
    resume_metadata: dict[str, Any]
    llm_messages: list[dict[str, Any]]
    iteration: int
    frames: list[dict[str, Any]] = field(default_factory=list)
    leaf: dict[str, Any] | None = None
    # 01a0690a: same doctrine as _PendingToolCall.scoped_tool_call_id above
    # -- the id the paired durable TOOL_CALL record actually carries.
    scoped_tool_call_id: str | None = None
    # Ticket 01a15327: the tool round the node's park left unfinished (``primer.agent.parked_round.ParkedRound``), as the agent session's
    # ``ParkedState`` carries it. The node's model can ask for several calls in one round and the park leaves at the one that asked to wait:
    # ``completed_results`` are the answers of the calls BEFORE it (ToolResultPart JSON, in order; recorded as the node parked),
    # ``remaining_calls`` the calls AFTER it (ToolCallPart JSON, in order; not run). ``_resume_agent_node`` runs the remaining calls and
    # answers every call of the round in one tool message. ``remaining_scoped_call_ids`` maps a remaining call's raw id to the scoped id of its
    # TOOL_CALL record (``stash_graph_scoped_ids``), so the results the resume drain writes pair with them. Empty for a park whose call was the
    # round's only one, and for a checkpoint written before these fields existed: the parked call alone is answered, as before.
    completed_results: list[dict[str, Any]] = field(default_factory=list)
    remaining_calls: list[dict[str, Any]] = field(default_factory=list)
    remaining_scoped_call_ids: dict[str, str] = field(default_factory=dict)
    # GR-4: when the wait ends, as ``_PendingToolCall.deadline``.
    deadline: str | None = None
    # Compaction controls: the soft-compaction edits the node's in-progress
    # turn made before it parked (HistoryEdit dicts), not yet persisted with
    # the turn's messages (persistence happens at end-of-turn, so they ride
    # the checkpoint instead). ``_resume_agent_node`` reloads them into the
    # guard and re-parks carry the turn's additions forward. Empty for a park
    # before an edit (and checkpoints written before this field existed).
    context_edits: list[dict[str, Any]] = field(default_factory=list)

    @property
    def is_own_approval_gate(self) -> bool:
        """True for an approval gate the NODE'S OWN agent raised (``_approval``, no ``frames``).

        The executor answers such an entry itself when it is resumed with a decision and no answer: it runs the approved call with the node's manager, or hands
        the model the rejection. The leaf of a nested entry (``frames``) belongs to a subagent or a child graph, and the worker's continuation walk resolves
        it; a yielding tool's entry (``ask_user``) is answered by its resume hook.
        """
        return self.tool_name == "_approval" and not self.frames


@dataclass
class _PendingToolWait:
    """One agent node's tool-call batch parked via
    :class:`~primer.model.yield_.ToolWaitPark` (Phase 3 stage 7a,
    01a0518b boundary d) instead of a single ``Yielded`` sentinel - the
    graph-surface sibling of :class:`_PendingToolCall` /
    :class:`_PendingAgentYield`.

    Captured when ``ToolWaitPark`` bubbles up from ``_stream_agent_node``;
    accumulated alongside the other two pending lists so a superstep can
    suspend on ANY MIX of the three (ordinary tool-call approval gates,
    agent-node yields, and claim-based tool_wait batches - one entry per
    fan-out sibling node that dispatched a batch as claims, independently
    of what any OTHER node in the same superstep did).

    ``outstanding_task_ids`` / ``notifying_results`` mirror
    ``ToolWaitPark``'s own fields exactly (see that class's docstring for
    why notifying results ride along here rather than through a second
    assembly path). ``primer.session.dispatch``'s except-branch (whichever
    fires - the classic ``YieldToWorker`` one when this coexists with a
    pending gate, or the flattened ``ToolWaitPark`` one when it doesn't)
    reads these to materialize ``ToolCallTask`` rows, so this dataclass
    stays JSON-able end to end (``notifying_results``' payload half is
    already a plain dict, not a typed ``ToolResultPart`` - the checkpoint
    round-trip needs it JSON-able either way).
    """

    node_id: str
    outstanding_task_ids: list[str]
    notifying_results: list[tuple[str, dict[str, Any]]]
    llm_messages: list[dict[str, Any]]
    iteration: int
    # scoped call id -> the provider's raw id for every call of this node's batch (S1b); see ``ToolWaitPark.call_ids``.
    call_ids: dict[str, str] = field(default_factory=dict)
    # scoped call id -> the scoped ids its job waits for, and the scoped ids that may run again after a crash
    # (``ToolWaitPark.after`` / ``.repeatable``).
    after: dict[str, list[str]] = field(default_factory=dict)
    repeatable: list[str] = field(default_factory=list)
    # Compaction controls: same doctrine as _PendingAgentYield.context_edits -
    # the node's ctx__ edits this batch's park was made after, carried so the
    # claims-batch resume rebuilds the guard with them.
    context_edits: list[dict[str, Any]] = field(default_factory=list)

