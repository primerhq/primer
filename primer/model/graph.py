"""Pydantic models for the agent-graph runtime.

A *graph* is a directed graph of agent nodes (and optionally
sub-graph nodes), connected by static or conditional edges. The
graph executor walks the graph in Pregel-style supersteps; each
node produces a :class:`NodeOutput` consumed by downstream nodes
through user-defined Jinja2 templates.

See ``docs/superpowers/specs/2026-05-03-agent-graph-design.md`` for
the surrounding design.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Any, ClassVar, Literal, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    field_validator,
    model_validator,
)

from primer.common.log import redact_credentials
from primer.model.access import Owned
from primer.model.work_priority import WorkPriority
from primer.model.chat import Message
from primer.model.common import Describeable, Identifiable
from primer.model.principal import PrincipalRef
from primer.model.workspace_session import SessionStatus


# ===========================================================================
# Node-runtime status (per-node, distinct from the agent-level SessionStatus)
# ===========================================================================


class NodeRuntimeStatus(str, Enum):
    """Per-node lifecycle within a graph execution.

    Distinct from :class:`primer.model.session.SessionStatus` because
    graphs add the ``pending`` (not yet reached) and ``failed``
    (errored out) states that don't apply to standalone agent
    sessions. The graph's :class:`SessionStatus` is aggregated FROM
    these per-node values.
    """

    PENDING = "pending"
    RUNNING = "running"
    WAITING = "waiting"
    ENDED = "ended"
    FAILED = "failed"


class NodeRuntimeState(BaseModel):
    """Per-node runtime state within a graph execution."""

    status: NodeRuntimeStatus = Field(
        default=NodeRuntimeStatus.PENDING,
        description="Current per-node status.",
    )
    last_run_iteration: int | None = Field(
        default=None,
        ge=0,
        description="Most recent graph iteration that ran this node, if any.",
    )
    last_run_at: datetime | None = Field(
        default=None,
        description="UTC instant of the most recent run.",
    )
    error: str | None = Field(
        default=None,
        description="Error message when ``status == FAILED``.",
    )

    @field_validator("error")
    @classmethod
    def _error_carries_no_credentials(cls, value: str | None) -> str | None:
        """The text is whatever the node's exception or error message printed (a tool's httpx error holds the request URL whole; a schema error
        quotes the failing value), and this row is served by the node_states route and written to the git-committed state.json
        (01a11fbc-ec5a): URL credentials, Bearer and Basic tokens are masked wherever the row is built."""
        return redact_credentials(value) if isinstance(value, str) else value


# ===========================================================================
# NodeOutput + GraphContext (Jinja-rendering + router-input shape)
# ===========================================================================


class NodeOutput(BaseModel):
    """One previously-executed node's contribution to ``GraphContext``."""

    text: str = Field(
        ...,
        description=(
            "Concatenated text from the node's last assistant "
            "message. Empty string if the assistant produced only "
            "tool calls or non-text parts."
        ),
    )
    parsed: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Parsed structured output (``json.loads`` of ``text``) "
            "when the node had ``response_format`` set; ``None`` "
            "otherwise."
        ),
    )
    history: list[Message] = Field(
        default_factory=list,
        description=(
            "Full message history for this node up to and including "
            "the most recent invocation."
        ),
    )
    iteration: int = Field(
        ...,
        ge=0,
        description="Graph iteration that produced this output.",
    )
    error: str | None = Field(
        default=None,
        description=(
            "Populated only when a node failed inside a fan-out subtree "
            "configured with `on_failure='collect'`. Every other failure "
            "path terminates the graph as before — no error-stamped "
            "NodeOutput is left in GraphContext.nodes."
        ),
    )

    ended_detail: str | None = Field(
        default=None,
        description=(
            "Failure code (e.g. 'tool_output_invalid', "
            "'tool_execution_failed'); populated when `error` is set. "
            "Mirrors WorkspaceSession.ended_detail's semantics."
        ),
    )

    @field_validator("error")
    @classmethod
    def _error_carries_no_credentials(cls, value: str | None) -> str | None:
        """A FanIn template renders ``n.error`` into the next prompt: URL credentials, Bearer and Basic tokens are masked wherever the output is
        built (01a11fbc-ec5a)."""
        return redact_credentials(value) if isinstance(value, str) else value


class ExecutionContext(BaseModel):
    """Shared, always-present ambient run context, exposed to templates as ``ctx``.

    One object is consumed by both templating layers — graph node templates (this
    layer) and, in a companion effort, the agent ``system_prompt``. Node templates
    only run inside graph execution, so ``surface`` is ``"workspace"`` (or
    ``"memory"`` for in-memory graph runs); the load-bearing fields are the
    identifiers, above all ``artifact_dir`` (the per-workflow directory downstream
    nodes read/write artifacts from). Always present so ``{{ ctx.surface }}`` works
    everywhere; frozen so a rendered context can't be mutated mid-run.
    """

    model_config = ConfigDict(frozen=True)

    surface: str = Field(
        default="memory",
        description=(
            "'workspace' for workspace graph runs; 'memory' for in-memory runs."
        ),
    )
    workspace_id: str | None = None
    session_id: str | None = Field(
        default=None,
        description="The current (possibly nested) graph_session_id.",
    )
    graph_id: str | None = None
    artifact_dir: str | None = Field(
        default=None,
        description=(
            "Workspace-root-relative per-workflow dir: artifacts/<session_id>."
        ),
    )
    principal: str | None = None
    identity: PrincipalRef | None = Field(
        default=None,
        description=(
            "Rich actor projection for this run (§8.4), exposed to templates "
            "as ctx.identity.{type,id,display,role,source,user_id}. Sourced from the "
            "session/chat's persisted initiated_by (system fallback for "
            "historical rows). Exposes no secrets. Distinct from the bare "
            "back-compat `principal` string above."
        ),
    )
    workspace_is_prime: bool = Field(
        default=False,
        description=(
            "True when this run's workspace is the install's default (prime), set by the "
            "build site from SystemState.default_workspace_id. A prompt part guarded on "
            "ctx.workspace_is_prime renders only in the prime workspace (the Primer "
            "agent's manager part, spec 5)."
        ),
    )
    now: str | None = Field(
        default=None, description="ISO-8601 UTC, captured once at construction."
    )


def build_execution_context(
    *,
    surface: str = "memory",
    workspace_id: str | None = None,
    session_id: str | None = None,
    graph_id: str | None = None,
    principal: str | None = None,
    identity: PrincipalRef | None = None,
    now: str | None = None,
    workspace_is_prime: bool = False,
) -> "ExecutionContext":
    """Single source of truth for an :class:`ExecutionContext`.

    ``artifact_dir`` is derived as ``artifacts/<session_id>`` (workspace-root-
    relative) when ``session_id`` is set, else ``None``. ``now`` defaults to the
    current UTC time in ISO-8601, captured once here; callers pass an explicit
    ``now`` for deterministic tests. ``workspace_is_prime`` is computed by the
    build site from ``SystemState.default_workspace_id`` (the run's workspace
    is the default one) and left to the default elsewhere.
    """
    artifact_dir = f"artifacts/{session_id}" if session_id else None
    if now is None:
        now = datetime.now(timezone.utc).isoformat()
    return ExecutionContext(
        surface=surface,
        workspace_id=workspace_id,
        session_id=session_id,
        graph_id=graph_id,
        artifact_dir=artifact_dir,
        principal=principal,
        identity=identity,
        now=now,
        workspace_is_prime=workspace_is_prime,
    )


class GraphContext(BaseModel):
    """Rendering context passed to Jinja2 templates AND callable routers."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    initial_input: Any = Field(
        ...,
        description=(
            "The graph's initial input. Historically a ``list[Message]`` "
            "(the messages passed to ``invoke()``); spec §4.3 widens "
            "this to ``Any`` so the workspace executor can seed it from "
            "``session.metadata['graph_input']`` (dict / str / list / "
            "any JSON-serialisable value). Begin-firing code branches "
            "on the runtime type to materialise the right NodeOutput."
        ),
    )
    iteration: int = Field(
        ...,
        ge=0,
        description="Current graph iteration (0 on entry-node execution).",
    )
    nodes: dict[str, "NodeOutput | list[NodeOutput]"] = Field(
        default_factory=dict,
        description=(
            "Completed node outputs keyed by node id. Fan-out targets "
            "surface as a list (the aggregator entry); individual "
            "synthesized instances are at ``nodes['target[i]']`` and "
            "are single NodeOutputs. Every non-fan-out node is a single "
            "NodeOutput."
        ),
    )
    ctx: ExecutionContext = Field(
        default_factory=build_execution_context,
        description=(
            "Ambient run context exposed to templates as ``ctx``. Defaults to a "
            "``surface='memory'`` context so in-memory graph runs and existing "
            "GraphContext constructions keep working; the workspace executor "
            "overrides it with real workspace ids."
        ),
    )


# ===========================================================================
# GraphNode discriminated union
# ===========================================================================


_DEFAULT_INPUT_TEMPLATE = (
    "{% for m in initial_input %}{{ m.parts[0].text }}\n{% endfor %}"
)


def _validate_json_schema(value: dict[str, Any] | None) -> dict[str, Any] | None:
    """Validate ``value`` against the JSON Schema 2020-12 meta-schema.

    Returns the input unchanged when valid (or ``None``). Raises
    :class:`ValueError` on a meta-schema violation so Pydantic surfaces
    it as a field-level ``ValidationError``. Spec §7.2: malformed
    schemas are rejected at save time rather than runtime.
    """
    if value is None:
        return value
    import jsonschema as _js
    try:
        _js.Draft202012Validator.check_schema(value)
    except _js.SchemaError as exc:
        raise ValueError(f"invalid JSON Schema: {exc.message}") from exc
    return value


class _AgentNodeRef(BaseModel):
    """Node that runs a single :class:`primer.model.agent.Agent`."""

    kind: Literal["agent"] = Field(
        default="agent",
        description="Discriminator tag identifying this node as an agent reference.",
    )
    id: str = Field(
        ...,
        min_length=1,
        description="Within-graph unique node id (e.g. 'researcher_1').",
    )
    agent_id: str = Field(
        ...,
        min_length=1,
        description="Identifier of the stored Agent this node executes.",
    )
    input_template: str = Field(
        default=_DEFAULT_INPUT_TEMPLATE,
        description=(
            "Jinja2 template rendered against :class:`GraphContext` "
            "to produce the user-role text appended to this node's "
            "history before invocation. Default concatenates the "
            "graph's initial input verbatim."
        ),
    )
    response_format: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Optional JSON Schema forwarded to the agent's "
            "``invoke(response_format=...)``. When set, the agent "
            "produces structured output and ``NodeOutput.parsed`` "
            "is populated. When ``None`` (default), the agent runs "
            "unconstrained and downstream nodes receive only the "
            "raw text + history."
        ),
    )
    profile_id: str | None = Field(
        default=None,
        description=(
            "Optional :class:`primer.model.model_profile.ModelProfile` id "
            "overriding the agent's own default for this node only. The "
            "agent's ``model.profile_id`` is a DEFAULT, so one agent "
            "definition can run on a cheap non-reasoning profile in one "
            "node and a reasoning profile in another. ``None`` (default) "
            "uses the agent's own."
        ),
    )
    description: str | None = Field(
        default=None,
        description="Free-form human-readable label for the UI.",
    )
    input_schema: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Designer metadata. After Jinja renders ``input_template``, "
            "if the result parses as JSON, the executor soft-validates "
            "against this schema and logs a WARNING on mismatch; never "
            "fails the node. Intent is UI assistance for template-"
            "building, not a runtime gate."
        ),
    )

    _validate_input_schema = field_validator("input_schema")(
        _validate_json_schema
    )
    _validate_response_format = field_validator("response_format")(
        _validate_json_schema
    )


class _BeginNode(BaseModel):
    """Entry-point node — pure data-shaping, no LLM call.

    Carries the graph's input contract. When ``input_schema`` is set,
    the session-create handler validates ``graph_input`` against it
    before the worker dispatches the graph.
    """

    kind: Literal["begin"] = "begin"
    id: str = Field(..., min_length=1)
    description: str | None = Field(
        default=None,
        description="Free-form human-readable label for the UI.",
    )
    input_schema: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Optional JSON Schema 2020-12 describing the graph's input. "
            "When set, the session-create handler validates ``graph_input`` "
            "against this schema; failure returns 422. When unset, the "
            "graph accepts any input shape (string, list[Message], dict)."
        ),
    )

    _validate_input_schema = field_validator("input_schema")(
        _validate_json_schema
    )


class _GraphNodeRef(BaseModel):
    """Node that delegates to a sub-graph (recursive composition)."""

    kind: Literal["graph"] = Field(
        default="graph",
        description="Discriminator tag identifying this node as a sub-graph reference.",
    )
    id: str = Field(..., min_length=1)
    graph_id: str = Field(
        ...,
        min_length=1,
        description="Identifier of the stored Graph this node delegates to.",
    )
    input_template: str = Field(
        default=_DEFAULT_INPUT_TEMPLATE,
        description=(
            "Jinja2 template rendered to produce the sub-graph's "
            "``initial_input`` (a single user-role :class:`Message`)."
        ),
    )
    description: str | None = Field(
        default=None,
        description="Free-form human-readable label for the UI.",
    )


class _EndNode(BaseModel):
    """Sink node carrying the graph's output contract.

    Pure data-shaping — when reached, renders ``output_template`` over
    the current ``GraphContext`` to produce the graph's final output.
    """

    kind: Literal["end"] = "end"
    id: str = Field(..., min_length=1)
    description: str | None = None
    output_template: str = Field(
        default="",
        description=(
            "Jinja2 template rendered over the GraphContext when End "
            "fires. The rendered string becomes the graph's final "
            "output. An empty template terminates the graph without an "
            "output payload."
        ),
    )
    output_schema: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Optional JSON Schema 2020-12. When set, the rendered "
            "output_template MUST parse as JSON conforming to this "
            "schema; failure ends the graph with "
            "ended_detail='end_output_invalid'."
        ),
    )

    _validate_output_schema = field_validator("output_schema")(
        _validate_json_schema
    )


class FanOutSpec(BaseModel):
    """One downstream-target configuration on a `_FanOutNode`.

    Spec B §1.1. Three kinds:
    - ``broadcast`` produces N synthesized instances of one target.
    - ``tee`` runs each named target once with the FanOut's input.
    - ``map`` parses a source list and runs one instance per item.
    """

    kind: Literal["broadcast", "tee", "map"]
    target_node_id: str | None = Field(default=None, description="broadcast + map")
    target_node_ids: list[str] | None = Field(default=None, description="tee")
    count: int | None = Field(default=None, ge=1, description="broadcast")
    source_node_id: str | None = Field(default=None, description="map")
    source_path: str | None = Field(
        default=None,
        description="map (dotted path + bracket indices, like BranchCondition.path)",
    )
    on_failure: Literal["fail_fast", "drain_then_fail", "collect"] = "fail_fast"

    @model_validator(mode="after")
    def _validate_kind(self) -> "FanOutSpec":
        if self.kind == "broadcast":
            if not self.target_node_id or self.count is None:
                raise ValueError("broadcast requires target_node_id + count")
            if self.target_node_ids or self.source_node_id or self.source_path:
                raise ValueError(
                    "broadcast forbids tee/map fields "
                    "(target_node_ids/source_node_id/source_path)"
                )
        elif self.kind == "tee":
            if not self.target_node_ids:
                raise ValueError("tee requires target_node_ids")
            if (
                self.target_node_id
                or self.count is not None
                or self.source_node_id
                or self.source_path
            ):
                raise ValueError(
                    "tee forbids broadcast/map fields "
                    "(target_node_id/count/source_node_id/source_path)"
                )
        else:  # "map"
            if not self.target_node_id or not self.source_node_id or not self.source_path:
                raise ValueError(
                    "map requires target_node_id + source_node_id + source_path"
                )
            if self.target_node_ids or self.count is not None:
                raise ValueError(
                    "map forbids tee/broadcast fields (target_node_ids/count)"
                )
        return self


class _FanOutNode(BaseModel):
    """Pure dispatching node — spawns parallel downstream executions.

    Spec B §1.1. Carries a ``specs`` list; each spec produces zero or
    more synthesized instance ids in ``GraphContext.nodes`` of the form
    ``f"{target}[{i}]"``. The aggregator entry ``nodes[target]`` is a
    ``list[NodeOutput]`` accumulated in index order.
    """

    kind: Literal["fan_out"] = "fan_out"
    id: str = Field(..., min_length=1)
    description: str | None = Field(
        default=None,
        description="Free-form human-readable label for the UI.",
    )
    specs: list[FanOutSpec] = Field(
        ...,
        min_length=1,
        description=(
            "At least one fan-out spec required. Multiple specs run "
            "concurrently — broadcast/tee/map can be mixed on one "
            "FanOut node."
        ),
    )


class _FanInNode(BaseModel):
    """Pure data-shaping aggregator that waits for all incoming branches.

    Spec B §1.1, §2.2. Unlike every other node kind, FanIn's ready-set
    logic is wait-for-all: it fires only when every incoming edge's
    source has produced a NodeOutput. For incoming edges whose source is
    a fan-out target, "all sources produced output" expands to "all
    synthesized instances produced output".
    """

    kind: Literal["fan_in"] = "fan_in"
    id: str = Field(..., min_length=1)
    description: str | None = None
    aggregate_template: str = Field(
        default="",
        description=(
            "Jinja2 template rendered over GraphContext when the FanIn "
            "fires. Result populates NodeOutput.text. Has access to the "
            "aggregator list at nodes[target] and individual instances "
            "at nodes['target[i]']."
        ),
    )
    output_schema: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Optional JSON Schema 2020-12. When set, the rendered "
            "aggregate_template MUST parse as JSON conforming to this "
            "schema; failure ends the graph with "
            "ended_detail='end_output_invalid'."
        ),
    )

    _validate_output_schema = field_validator("output_schema")(
        _validate_json_schema
    )


class _ToolCallNode(BaseModel):
    """Direct tool invocation as a graph node.

    Spec B §1.1, §2.3. Resolves ``tool_id`` via the workspace session's
    ``ToolExecutionManager`` surface at runtime. Honors approval-yielding
    tools by checkpointing the graph executor and yielding the session
    to WAITING (Spec B §4.8) — implemented in Phase 6 of the plan.
    """

    kind: Literal["tool_call"] = "tool_call"
    id: str = Field(..., min_length=1)
    description: str | None = None
    tool_id: str = Field(
        ...,
        min_length=1,
        description=(
            "Scoped tool id ('toolset_id__bare_name'). Save-time syntax "
            "check only — existence is checked when the tool manager "
            "dispatches at runtime."
        ),
    )
    arguments: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Argument object. Any string leaf is rendered as a Jinja "
            "template against GraphContext at runtime; non-string leaves "
            "pass through. Ignored when arguments_template is set."
        ),
    )
    arguments_template: str | None = Field(
        default=None,
        description=(
            "Optional escape hatch: full-JSON Jinja template that "
            "shadows ``arguments``. Used when callers need to produce "
            "dynamic argument structure (variable list length, etc)."
        ),
    )
    output_schema: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Optional JSON Schema 2020-12. When set, the tool's "
            "result.output MUST parse as JSON conforming to this "
            "schema; failure ends the graph with "
            "ended_detail='tool_output_invalid'."
        ),
    )

    _validate_output_schema = field_validator("output_schema")(
        _validate_json_schema
    )


GraphNode = Annotated[
    _AgentNodeRef | _GraphNodeRef | _BeginNode | _EndNode | _FanOutNode | _FanInNode | _ToolCallNode,
    Field(discriminator="kind"),
]


# ===========================================================================
# Router discriminated union
# ===========================================================================


class BranchCondition(BaseModel):
    """One predicate inside a JsonPathRouter branch.

    Resolves ``path`` against the source node's ``NodeOutput.parsed``
    via dotted-segment + bracket-index walking, then applies ``op``.

    Missing-path rule: when the path doesn't resolve, EVERY operator
    returns False — including ``ne`` and ``not_in``. Use ``exists`` to
    test presence.
    """

    path: str = Field(
        ...,
        description=(
            "Dotted path with bracket indexing (`a.b[2].c`) into "
            "NodeOutput.parsed of the conditional edge's source node."
        ),
    )
    op: Literal[
        "eq", "ne", "gt", "gte", "lt", "lte", "in", "not_in", "exists"
    ]
    value: Any | None = Field(
        default=None,
        description=(
            "Operand on the right of the comparison. Unused for `exists`. "
            "For `in`/`not_in` MUST be a list."
        ),
    )


class JsonPathBranch(BaseModel):
    """One branch of a JsonPathRouter.

    All ``conditions`` must hold (AND). An empty list matches
    everything — useful as a catch-all branch placed at the end of the
    branches list.
    """

    conditions: list[BranchCondition] = Field(default_factory=list)
    to_node: str = Field(
        ...,
        min_length=1,
        description="Target node id when this branch matches.",
    )


class _JsonPathRouter(BaseModel):
    """Routes by JSON-path matching against the source's parsed output.

    Requires the source node to have ``response_format`` set so
    :attr:`NodeOutput.parsed` is populated. Branches are evaluated
    in order; first match wins. ``default_to`` fires when no
    branch matches; if ``None`` and no branch matches the graph
    terminates with ``ended_reason='failed'``.
    """

    kind: Literal["json_path"] = Field(
        default="json_path",
        description="Discriminator tag identifying this router as JSON-path-based.",
    )
    branches: list[JsonPathBranch] = Field(
        ...,
        min_length=1,
        description="Ordered branches; first match wins.",
    )
    default_to: str | None = Field(
        default=None,
        description=(
            "Fallback target when no branch matches. ``None`` means "
            "the graph terminates with ``ended_reason='failed'``."
        ),
    )


class _CallableRouter(BaseModel):
    """Routes via a registered Python callable.

    ``callable_id`` is resolved at run time against the executor's
    :class:`primer.graph.RouterRegistry`. The callable signature is
    ``(context: GraphContext, source: NodeOutput) -> str`` (sync or
    async); the returned string MUST be the id of an existing node.
    """

    kind: Literal["callable"] = Field(
        default="callable",
        description="Discriminator tag identifying this router as callable-backed.",
    )
    callable_id: str = Field(
        ...,
        min_length=1,
        description="Lookup key in the executor's RouterRegistry.",
    )


GraphRouter = Annotated[
    _JsonPathRouter | _CallableRouter,
    Field(discriminator="kind"),
]


# ===========================================================================
# GraphEdge discriminated union
# ===========================================================================


class _StaticEdge(BaseModel):
    """Unconditional edge: always fires from ``from_node`` to ``to_node``."""

    kind: Literal["static"] = Field(
        default="static",
        description="Discriminator tag identifying this edge as static.",
    )
    from_node: str = Field(..., min_length=1)
    to_node: str = Field(..., min_length=1)


class _ConditionalEdge(BaseModel):
    """Router-driven edge: the router decides the destination."""

    kind: Literal["conditional"] = Field(
        default="conditional",
        description="Discriminator tag identifying this edge as conditional.",
    )
    from_node: str = Field(..., min_length=1)
    router: GraphRouter = Field(
        ...,
        description="Router resolving the next node from GraphContext.",
    )


GraphEdge = Annotated[
    _StaticEdge | _ConditionalEdge,
    Field(discriminator="kind"),
]


# ===========================================================================
# Graph
# ===========================================================================


class Graph(Owned, Describeable):
    """A directed graph of agent nodes (and optionally sub-graph nodes).

    Inherits ``id`` and ``description`` from :class:`Describeable`.
    Persisted via :class:`primer.int.Storage` with model class
    ``Graph``.

    Cyclic graphs MUST set ``max_iterations`` to bound execution;
    otherwise a stuck cycle runs unbounded. Acyclic graphs may leave
    it ``None`` (the executor still terminates on terminal nodes /
    dead ends).
    """

    _id_prefix: ClassVar[str] = "graph"

    default_priority: WorkPriority = Field(
        default=0, description="Priority for a new session from a noninteractive trigger fire.",
    )

    nodes: list[GraphNode] = Field(
        default_factory=list,
        description=(
            "Discriminated union of agent / subgraph / terminal nodes. "
            "May be empty: an empty or partial graph is a valid *draft* "
            "that persists fine but is not runnable until it satisfies the "
            "runnability invariants checked by :meth:`assert_runnable` "
            "(enforced at session-start, not at creation)."
        ),
    )
    edges: list[GraphEdge] = Field(
        default_factory=list,
        description="Static or conditional edges connecting nodes.",
    )
    max_iterations: PositiveInt | None = Field(
        default=None,
        description=(
            "Hard cap on supersteps. ``None`` means unbounded. "
            "Recommended for any graph that contains a cycle."
        ),
    )
    on_max_iterations: str | None = Field(
        default=None,
        description=(
            "Optional node id to route to (once) when ``max_iterations`` is "
            "hit, INSTEAD of failing with ``max_iterations_exceeded``. Use it to point a "
            "bounded loop at its finalize/report node so the cap is a "
            "graceful landing rather than a crash. Must reference an existing "
            "node that can still reach an End. ``None`` keeps the hard-fail "
            "behaviour."
        ),
    )

    @model_validator(mode="after")
    def _validate_topology(self) -> "Graph":
        # Persist-time validation enforces only *referential integrity* —
        # the rules that must hold for the stored row to make sense at
        # all, regardless of whether the graph is a finished, runnable
        # graph or a half-built draft:
        #   - Unique node ids
        #   - ``on_max_iterations`` (when set) references an existing node
        #   - Every edge endpoint (static to_node, conditional router
        #     branch to_node / default_to, from_node) references an
        #     existing node id
        #   - Begin has no incoming edges / End has no outgoing edges
        #   - FanOut / FanIn structural rules (Spec B §1.3)
        #
        # The *runnability* invariants (exactly one Begin, >=1 End, every
        # End reachable from Begin, bounded loops) are intentionally NOT
        # enforced here: an empty or partial graph is a valid draft. Those
        # are checked at session-start via :meth:`assert_runnable`.
        #
        # An empty graph (no nodes) trivially satisfies every referential
        # rule below, so it early-returns as a valid draft.
        ids: set[str] = set()
        for n in self.nodes:
            if n.id in ids:
                raise ValueError(
                    f"duplicate node id {n.id!r}; node ids must be unique within a graph"
                )
            ids.add(n.id)

        if self.on_max_iterations is not None and self.on_max_iterations not in ids:
            raise ValueError(
                f"on_max_iterations {self.on_max_iterations!r} does not match any "
                "node id"
            )

        begins = [n for n in self.nodes if n.kind == "begin"]
        ends = [n for n in self.nodes if n.kind == "end"]
        # NOTE: exactly-one-Begin / >=1-End are *runnability* invariants
        # (see assert_runnable), not persist-time rules. Resolve the unique
        # Begin id only when there IS exactly one; the incoming-edge rule
        # below is skipped for zero-or-many-Begin drafts.
        begin_id = begins[0].id if len(begins) == 1 else None
        end_ids = {e.id for e in ends}

        # Build adjacency from static + conditional edges; conditional
        # routers may name multiple targets (branches + default_to).
        # ``incoming`` tracks STATICALLY KNOWN incoming edges only — it
        # backs the "Begin has no incoming" rule, which can only be
        # enforced against edges whose targets we can verify at
        # validation time. ``outgoing`` is used for reachability and
        # includes callable-router edges as connecting from the source
        # to every non-Begin node (the callable can return any node id
        # at run time, so we conservatively treat it as ``reaches any``).
        outgoing: dict[str, set[str]] = {n.id: set() for n in self.nodes}
        incoming: dict[str, set[str]] = {n.id: set() for n in self.nodes}
        for edge in self.edges:
            if edge.from_node not in ids:
                raise ValueError(
                    f"edge.from_node {edge.from_node!r} does not match any node id"
                )
            if isinstance(edge, _StaticEdge):
                if edge.to_node not in ids:
                    raise ValueError(
                        f"edge.to_node {edge.to_node!r} does not match any node id"
                    )
                outgoing[edge.from_node].add(edge.to_node)
                incoming[edge.to_node].add(edge.from_node)
            else:  # _ConditionalEdge
                router = edge.router
                if isinstance(router, _JsonPathRouter):
                    targets: set[str] = set()
                    for branch in router.branches:
                        if branch.to_node not in ids:
                            raise ValueError(
                                f"branch.to_node {branch.to_node!r} does not match any node id"
                            )
                        targets.add(branch.to_node)
                    if router.default_to is not None:
                        if router.default_to not in ids:
                            raise ValueError(
                                f"router.default_to {router.default_to!r} does not match any node id"
                            )
                        targets.add(router.default_to)
                    for t in targets:
                        outgoing[edge.from_node].add(t)
                        incoming[t].add(edge.from_node)
                else:
                    # _CallableRouter: targets unknown at validation
                    # time. Conservatively treat the router as
                    # potentially routing to any non-Begin node for
                    # reachability purposes; skip ``incoming`` so we
                    # don't spuriously flag Begin as having a
                    # statically-known incoming edge.
                    for nid in ids:
                        if nid == begin_id:
                            continue
                        outgoing[edge.from_node].add(nid)

        if begin_id is not None and incoming[begin_id]:
            raise ValueError(
                f"Begin node {begin_id!r} must have no incoming edges"
            )
        for end_id in end_ids:
            if outgoing[end_id]:
                raise ValueError(
                    f"End node {end_id!r} must have no outgoing edges"
                )

        # ===== Spec B §1.3 rules =====
        fanout_ids = {n.id for n in self.nodes if n.kind == "fan_out"}
        begin_ids = {n.id for n in self.nodes if n.kind == "begin"}

        # FanOut has no outgoing edges in graph.edges - targets live on specs.
        for e in self.edges:
            if e.from_node in fanout_ids:
                raise ValueError(
                    f"FanOut node {e.from_node!r} cannot have outgoing edges "
                    f"in graph.edges - its targets live on `specs`"
                )

        # Build the set of all fan-out target ids (used for map source check).
        all_fanout_target_ids: set[str] = set()
        for nn in self.nodes:
            if nn.kind != "fan_out":
                continue
            for sp in nn.specs:
                if sp.kind in ("broadcast", "map"):
                    if sp.target_node_id is not None:
                        all_fanout_target_ids.add(sp.target_node_id)
                else:  # tee
                    for tid in (sp.target_node_ids or []):
                        all_fanout_target_ids.add(tid)

        # FanOut spec targets exist + are not Begin or another FanOut.
        for n in self.nodes:
            if n.kind != "fan_out":
                continue
            for spec in n.specs:
                if spec.kind in ("broadcast", "map"):
                    targets = [spec.target_node_id] if spec.target_node_id else []
                else:  # tee
                    targets = list(spec.target_node_ids or [])
                for tid in targets:
                    if tid not in ids:
                        raise ValueError(
                            f"FanOut {n.id!r} spec target {tid!r} does not exist"
                        )
                    if tid in begin_ids:
                        raise ValueError(
                            f"FanOut {n.id!r} cannot target Begin node {tid!r}"
                        )
                    if tid in fanout_ids:
                        raise ValueError(
                            f"FanOut {n.id!r} cannot target another FanOut {tid!r}"
                        )
                if spec.kind == "map":
                    if spec.source_node_id not in ids:
                        raise ValueError(
                            f"FanOut {n.id!r} map source {spec.source_node_id!r} does not exist"
                        )
                    if spec.source_node_id in all_fanout_target_ids:
                        raise ValueError(
                            f"FanOut {n.id!r} map source {spec.source_node_id!r} "
                            "is itself a fan-out target - source list must be deterministic"
                        )

        # FanIn must have >=1 incoming edge.
        for n in self.nodes:
            if n.kind != "fan_in":
                continue
            if not any(e.to_node == n.id for e in self.edges if isinstance(e, _StaticEdge)) and not any(
                self._conditional_targets_include(e, n.id)
                for e in self.edges
                if isinstance(e, _ConditionalEdge)
            ):
                raise ValueError(
                    f"FanIn {n.id!r} must have at least one incoming edge"
                )

        # Runnability invariants (End reachability, loopability, exactly
        # one Begin, >=1 End) are deliberately NOT enforced here — see
        # :meth:`assert_runnable`, called at session-start.
        return self

    def assert_runnable(self) -> None:
        """Raise ``ValueError`` if this graph cannot be executed.

        Persist-time validation (:meth:`_validate_topology`) permits empty
        and partial graphs as drafts; a graph must only satisfy these
        *runnability* invariants when a session actually binds to it
        (session-start):

        * the graph has at least one node,
        * exactly one Begin node,
        * at least one End node,
        * every End is forward-reachable from Begin, and
        * any loop (directed cycle or callable router) is bounded by
          ``max_iterations``.

        The message enumerates *every* problem found so the operator can
        fix them in one pass rather than one-at-a-time.
        """
        problems = self._runnability_problems()
        if problems:
            raise ValueError(
                f"graph {self.id!r} is not runnable: " + "; ".join(problems)
            )

    def _runnability_problems(self) -> list[str]:
        """Return a list of human-readable runnability problems (empty
        when the graph is runnable). Backs :meth:`assert_runnable`."""
        problems: list[str] = []
        if not self.nodes:
            problems.append("graph is empty (no nodes)")
            return problems

        begins = [n for n in self.nodes if n.kind == "begin"]
        ends = [n for n in self.nodes if n.kind == "end"]
        if len(begins) != 1:
            problems.append(
                f"graph must have exactly one Begin node; got {len(begins)}"
            )
        if len(ends) < 1:
            problems.append("graph must have at least one End node")

        # ===== Loopability =====
        # A graph that can loop without an iteration ceiling runs unbounded
        # (cyclic supersteps never terminate). Require ``max_iterations``
        # whenever the graph can loop: either a directed cycle exists over
        # the statically-known edges (static + json-path conditional +
        # fanout-spec targets), OR a callable router is present (it can
        # return ANY node id at run time). The callable router's synthetic
        # "routes-to-any-node" edges are intentionally EXCLUDED from the
        # cycle adjacency; its presence alone triggers the rule.
        has_callable_router = any(
            isinstance(e, _ConditionalEdge) and isinstance(e.router, _CallableRouter)
            for e in self.edges
        )
        cycle_adj: dict[str, set[str]] = {n.id: set() for n in self.nodes}
        for edge in self.edges:
            if edge.from_node not in cycle_adj:
                continue
            if isinstance(edge, _StaticEdge):
                if edge.to_node in cycle_adj:
                    cycle_adj[edge.from_node].add(edge.to_node)
            elif isinstance(edge, _ConditionalEdge) and isinstance(
                edge.router, _JsonPathRouter
            ):
                for branch in edge.router.branches:
                    if branch.to_node in cycle_adj:
                        cycle_adj[edge.from_node].add(branch.to_node)
                if edge.router.default_to is not None and edge.router.default_to in cycle_adj:
                    cycle_adj[edge.from_node].add(edge.router.default_to)
        for n in self.nodes:
            if n.kind != "fan_out":
                continue
            for spec in n.specs:
                if spec.kind in ("broadcast", "map"):
                    if spec.target_node_id is not None and spec.target_node_id in cycle_adj:
                        cycle_adj[n.id].add(spec.target_node_id)
                else:
                    for tid in (spec.target_node_ids or []):
                        if tid in cycle_adj:
                            cycle_adj[n.id].add(tid)

        if (self._has_cycle(cycle_adj) or has_callable_router) and (
            self.max_iterations is None
        ):
            problems.append(
                "cyclic graph (or callable router) requires max_iterations "
                "to bound execution"
            )

        # ===== End reachability (only meaningful with a unique Begin) =====
        if len(begins) == 1 and ends:
            begin_id = begins[0].id
            end_ids = {e.id for e in ends}
            adj: dict[str, set[str]] = {n.id: set() for n in self.nodes}
            for edge in self.edges:
                if edge.from_node not in adj:
                    continue
                if isinstance(edge, _StaticEdge):
                    if edge.to_node in adj:
                        adj[edge.from_node].add(edge.to_node)
                elif isinstance(edge, _ConditionalEdge):
                    router = edge.router
                    if isinstance(router, _JsonPathRouter):
                        for branch in router.branches:
                            if branch.to_node in adj:
                                adj[edge.from_node].add(branch.to_node)
                        if router.default_to is not None and router.default_to in adj:
                            adj[edge.from_node].add(router.default_to)
                    else:
                        # _CallableRouter: may route to any non-Begin node.
                        for nid in adj:
                            if nid != begin_id:
                                adj[edge.from_node].add(nid)
            for n in self.nodes:
                if n.kind != "fan_out":
                    continue
                for spec in n.specs:
                    if spec.kind in ("broadcast", "map"):
                        if spec.target_node_id is not None and spec.target_node_id in adj:
                            adj[n.id].add(spec.target_node_id)
                    else:
                        for tid in (spec.target_node_ids or []):
                            if tid in adj:
                                adj[n.id].add(tid)
            seen_nodes: set[str] = {begin_id}
            frontier: list[str] = [begin_id]
            while frontier:
                cur = frontier.pop()
                for nxt in adj.get(cur, ()):
                    if nxt in seen_nodes:
                        continue
                    seen_nodes.add(nxt)
                    frontier.append(nxt)
            missing = end_ids - seen_nodes
            if missing:
                problems.append(
                    f"End nodes not reachable from Begin: {sorted(missing)}"
                )

        return problems

    @staticmethod
    def _has_cycle(adj: dict[str, set[str]]) -> bool:
        """True if the directed graph in ``adj`` contains a cycle.

        DFS with a three-colour (white/grey/black) visiting set; a
        back-edge into a node currently on the recursion stack means a
        cycle. Iterative to avoid recursion-depth limits on large graphs.
        """
        WHITE, GREY, BLACK = 0, 1, 2
        colour: dict[str, int] = {n: WHITE for n in adj}
        for start in adj:
            if colour[start] != WHITE:
                continue
            # Stack of (node, iterator-over-children).
            stack: list[tuple[str, list[str]]] = [(start, list(adj[start]))]
            colour[start] = GREY
            while stack:
                node, children = stack[-1]
                if children:
                    nxt = children.pop()
                    c = colour.get(nxt, BLACK)
                    if c == GREY:
                        return True
                    if c == WHITE:
                        colour[nxt] = GREY
                        stack.append((nxt, list(adj.get(nxt, ()))))
                else:
                    colour[node] = BLACK
                    stack.pop()
        return False

    @staticmethod
    def _conditional_targets_include(edge: "_ConditionalEdge", node_id: str) -> bool:
        """True if a conditional edge's router statically targets ``node_id``."""
        router = edge.router
        if isinstance(router, _JsonPathRouter):
            for b in router.branches:
                if b.to_node == node_id:
                    return True
            if router.default_to == node_id:
                return True
            return False
        # _CallableRouter: targets unknown at validation time; treat as
        # potentially reaching anything for incoming-edge purposes.
        return True


# ===========================================================================
# GraphThread + GraphNodeMessage (storage-backed runtime; consumed by G2)
# ===========================================================================


class GraphThread(Identifiable):
    """One execution of one graph (standalone, storage-backed).

    Persisted via :class:`primer.int.Storage` with model class
    ``GraphThread``. The G2 sub-project introduces this as the
    parent row for per-node :class:`GraphNodeMessage` rows; the
    type lives here so the model layer is self-contained.

    A create without an ``id`` is assigned ``gt-<hex>``, the scheme every
    entity with an ``_id_prefix`` uses and the prefix
    :meth:`primer.graph.executor.GraphExecutor.open_thread` writes (lead
    ruling 3 of ticket 01a16d48).
    """

    _id_prefix: ClassVar[str] = "gt"

    graph_id: str = Field(..., min_length=1)
    title: str | None = Field(default=None)
    created_at: datetime = Field(...)
    last_activity_at: datetime = Field(...)
    iteration: int = Field(default=0, ge=0)
    node_states: dict[str, NodeRuntimeState] = Field(default_factory=dict)
    status: SessionStatus = Field(
        default=SessionStatus.RUNNING,
        description="Aggregated graph status; derived from per-node statuses.",
    )
    ended_reason: Literal[
        "completed",
        "failed",
        "cancelled",
        "max_iterations_exceeded",
    ] | None = Field(
        default=None,
        description=(
            "Set when ``status == ENDED``. A run that ``max_iterations`` "
            "stopped (with no ``on_max_iterations`` landing) ends "
            "``max_iterations_exceeded``; every other failure ends "
            "``failed``."
        ),
    )
    ended_detail: str | None = Field(
        default=None,
        description=(
            "Spec §5.4 failure code (e.g. ``end_output_invalid``, "
            "``template_error``, ``routing_failed``) carried alongside "
            "``ended_reason='failed'``, and ``max_iterations_exceeded`` "
            "alongside the ``ended_reason`` of the same name. ``None`` for "
            "successful completions and for ``cancelled``."
        ),
    )
    node_context_edits: dict[str, list[dict[str, Any]]] = Field(
        default_factory=dict,
        description=(
            "Per-node soft-compaction history edits (compaction controls), "
            "stored beside the node's :class:`GraphNodeMessage` rows: node "
            "id -> the node's recorded edits as dicts (op, anchors, text, "
            "summary_anchor, after_messages). Empty for a node that never "
            "made a ctx__ edit; absent means none."
        ),
    )


class GraphNodeMessage(Identifiable):
    """One message persisted under a :class:`GraphThread`'s node.

    Scoped by ``node_id`` so a single graph thread holds many
    independent message histories (one per node).
    """

    graph_thread_id: str = Field(..., min_length=1)
    node_id: str = Field(..., min_length=1)
    role: Literal["user", "assistant", "system", "tool"] = Field(...)
    parts: list[Any] = Field(
        ...,
        min_length=1,
        description=(
            "List of :class:`primer.model.chat.Part` instances. Typed "
            "as ``list[Any]`` here to avoid a circular import of the "
            "Part union; downstream consumers re-cast via "
            "``Message(role=..., parts=row.parts)``."
        ),
    )
    created_at: datetime = Field(...)
    iteration: int = Field(..., ge=0)
    sequence: int = Field(
        ...,
        ge=0,
        description=(
            "Per-(graph_thread, node) monotonic sequence; secondary "
            "sort key after ``iteration`` for cursor-paginated history."
        ),
    )


#: The ``ended_reason`` values of a run that did not succeed and was not cancelled: a reader of a graph run's outcome that asks "did it fail"
#: matches on these, never on ``failed`` alone (a capped run ends ``max_iterations_exceeded``: lead ruling 4 of ticket 01a16d48).
FAILED_ENDED_REASONS: frozenset[str] = frozenset({"failed", "max_iterations_exceeded"})


__all__ = [
    "BranchCondition",
    "FAILED_ENDED_REASONS",
    "ExecutionContext",
    "Graph",
    "GraphContext",
    "build_execution_context",
    "GraphEdge",
    "GraphNode",
    "GraphNodeMessage",
    "GraphRouter",
    "GraphThread",
    "JsonPathBranch",
    "NodeOutput",
    "NodeRuntimeState",
    "NodeRuntimeStatus",
]


# ===========================================================================
# Forward-reference finalisation (import-order-independent)
# ===========================================================================
#
# ``primer.model.workspace_session`` imports ``SessionStatus`` from *this*
# module at its top level (it is the ``GraphThread.status`` field annotation
# above). So when ``primer.model.graph`` is the FIRST module in an import chain
# to load -- e.g. ``primer.agent.base`` -> ``primer.agent.prompt_render`` ->
# ``from primer.model.graph import ExecutionContext`` -- Python runs
# ``workspace_session`` to completion *while ``Graph`` here is still undefined*.
# ``workspace_session._rebuild_models()`` fires at that moment, cannot
# ``from primer.model.graph import Graph`` (this module is mid-load), swallows
# the ImportError, and leaves ``AgentSessionBinding`` / ``GraphSessionBinding``
# / ``WorkspaceSession`` with unresolved ``Agent`` / ``Graph`` forward refs.
# That in turn leaves ``_CreateSessionArgs`` (in ``primer.toolset.workspaces``,
# which embeds the ``SessionBinding`` union) permanently un-buildable.
#
# Now that ``Graph`` is defined, finish the rebuild that workspace_session had
# to abandon. ``_rebuild_models()`` is idempotent, so this is a no-op when
# workspace_session already resolved the refs on its own (it loaded standalone
# first). Together the two call sites make forward-ref resolution independent
# of which module loads first.
from primer.model import workspace_session as _workspace_session  # noqa: E402

_workspace_session._rebuild_models()
