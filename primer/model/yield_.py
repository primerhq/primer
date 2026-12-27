"""Yielding-tool protocol primitives.

A *yielding tool* suspends the calling agent's turn until an external event fires: the worker stores the turn's state,
releases its lease and claims other sessions; when the event fires, any worker resumes the turn through the tool's
:meth:`resume` hook.

The dataclasses are frozen and hold only primitives, ``datetime`` and nested dicts of them, so they survive the park as
JSONB. ``ToolContext.inform`` is the exception: a runtime sink that is never persisted.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from primer.model.principal import ActorRef, PrincipalRef


if TYPE_CHECKING:
    from primer.model.chat import ToolResultPart


# ===========================================================================
# The deadline of one graph wait (GR-4)
# ===========================================================================

#: The limit a wait for something that may never happen gets when the call names none: ``wait_for_event``, ``watch_files``
#: and a python tool's watch or timer. Every other wait with no timeout of its own has no limit.
DEFAULT_WAIT_SECONDS = 3600.0


def wait_ends_at(timeout: float | None, now: datetime) -> datetime | None:
    """When a wait that started at ``now`` with a limit of ``timeout`` seconds ends; None when it has no limit (or one so
    far off that no date can hold it).
    """
    if timeout is None:
        return None
    try:
        return now + timedelta(seconds=timeout)
    except OverflowError:
        return None


def wait_deadline(timeout: float | None, now: datetime | None = None) -> str | None:
    """:func:`wait_ends_at` as a pending graph entry stores it (ISO-8601, UTC), starting now unless told otherwise.

    Stamped when the node parks, so a re-park on its siblings does not restart its clock."""
    end = wait_ends_at(timeout, now or datetime.now(timezone.utc))
    return None if end is None else end.isoformat()


def parse_wait_deadline(value: Any) -> datetime | None:
    """A pending graph entry's stored ``deadline``; None when it has no limit or cannot be read (a damaged checkpoint)."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


# ===========================================================================
# The identity of one human gate
# ===========================================================================

GATE_ID_KEY = "gate_id"
"""Where a gate's id lives: ``resume_metadata["gate_id"]`` of its pending entry (an approval park or an ``ask_user`` park)."""

GATE_ID_PATTERN = r"^[0-9a-f]{32}$"
"""What a gate id looks like on the wire (the respond bodies refuse anything else with a 422)."""


def new_gate_id() -> str:
    """Mint the id of a gate that is being created.

    A provider repeats its ``tool_call_id`` across rounds, and the approval / ask_user event keys are built from it, so neither identifies WHICH
    gate a decision answers. The id is minted once, when the gate is created, and rides in the pending entry's ``resume_metadata``, which the
    graph checkpoint round-trips verbatim: it survives every re-park for as long as the gate stays pending, and a later gate under the same raw
    id gets another. (The session's ``parked_at`` cannot stand in for it: answering one gate of a multi-gate graph park re-stamps it while the
    siblings are still pending.)
    """
    return uuid.uuid4().hex


def gate_id_of(resume_metadata: "dict[str, Any] | None") -> str | None:
    """The gate id stamped in a pending entry's ``resume_metadata``; ``None`` for a park written before gates had one."""
    value = (resume_metadata or {}).get(GATE_ID_KEY)
    return value if isinstance(value, str) and value else None


WAKE_GATE_ID_KEY = "__yield_gate_id__"
"""Where a human decision's wake payload names the gate it decided.

The wake of a decision is delivered by event key alone and at least once, so one redelivered after the session re-parked under the same provider id (the same
event key, a new gate) used to flip the NEW gate with the old decision. The key has the primer-internal ``__yield_`` prefix, so the resume classification
strips it from a real reply and no hook or approval classifier ever sees it."""


WAKE_PARK_KEY = "__yield_parked_at__"
"""Where a wake published by a producer that READ the park names the park it read (its ``parked_at``, ISO 8601). The producers that stamp it: a trigger fire
(``respond_to_yield``), an external tool result, the cancel of a non-gate yield, the steer route's cancel of external calls and a ``wait_for_event`` delivery.

Machine wakes carry no gate, are delivered by event key alone and at least once, and one redelivered after the session re-parked under the same key would
decide the new park. The flip refuses a single park whose ``parked_at`` is another one. A graph park gets a fresh ``parked_at`` whenever a sibling is
resolved, so for a graph the stamp is not judged. Primer-internal (``__yield_`` prefix): stripped before any hook sees the payload."""


def with_wake_park(payload: "dict[str, Any]", parked_at: "datetime | None") -> "dict[str, Any]":
    """``payload`` plus the park its producer read (:data:`WAKE_PARK_KEY`); unchanged when the row has no ``parked_at``."""
    if parked_at is None:
        return payload
    return {**payload, WAKE_PARK_KEY: parked_at.isoformat()}


WAKE_ENTRY_KEY = "__yield_entry__"
"""Where a wake published by a producer that answers one specific pending ENTRY names it: the subscription of a trigger fire or a ``wait_for_event`` delivery
(``resume_metadata.subscription_id``), the call row of an external tool result (``resume_metadata.external_call_row_id``).

The park stamp (:data:`WAKE_PARK_KEY`) fences a single park only: a graph park re-parks with a fresh ``parked_at`` whenever a sibling is resolved, so it is
exempt. An entry's identity survives that, as a gate's id does, and the flip compares it with the entry that waits on the event key.
Primer-internal (``__yield_`` prefix): stripped before any hook sees the payload."""


def entry_id_of(resume_metadata: "dict[str, Any] | None") -> str | None:
    """The identity a machine producer can name for the pending entry whose ``resume_metadata`` this is, or ``None`` (a gate, a sleep, a park from before)."""
    meta = resume_metadata or {}
    return meta.get("subscription_id") or meta.get("external_call_row_id") or None


def with_wake_entry(payload: "dict[str, Any]", entry_id: str | None) -> "dict[str, Any]":
    """``payload`` plus the entry it answers (:data:`WAKE_ENTRY_KEY`); unchanged when the producer has no id to name."""
    if not entry_id:
        return payload
    return {**payload, WAKE_ENTRY_KEY: entry_id}


def with_wake_gate(payload: "dict[str, Any]", gate_id: str | None) -> "dict[str, Any]":
    """``payload`` plus the gate it decides (:data:`WAKE_GATE_ID_KEY`); unchanged for a gate with no id (a park from before gates had one)."""
    if not gate_id:
        return payload
    return {**payload, WAKE_GATE_ID_KEY: gate_id}


def wake_gate_id_of(raw_payload: "Any") -> str | None:
    """The gate a human decision's RAW wake payload names (:data:`WAKE_GATE_ID_KEY`), or ``None`` (a wake from before gates had ids, a machine wake, a reply that is not a dict).

    Read it from the raw wake: the resume classification strips the key from a real reply, so the payload a walk is handed no longer says which gate it decided."""
    named = raw_payload.get(WAKE_GATE_ID_KEY) if isinstance(raw_payload, dict) else None
    return named if isinstance(named, str) and named else None


# ===========================================================================
# A person's message answering a pending ask_user
# ===========================================================================

ASK_USER_MESSAGE_ANSWER_KEYS = ("answered", "person_said")
"""The exact keys of the result a person's message answers a pending ``ask_user`` with.

The resumed ``ask_user`` call returns exactly ``{"answered": False, "person_said":
<the text>}`` - NOT checked against the question's ``response_schema`` (a person's
free-text reply is outside it). The wake payload that produces it carries the
person's text under :data:`ASK_USER_PERSON_SAID_KEY`; the resume hook
(``primer.toolset.system.ask_user_resume``) recognises it by that key and builds
the result with :func:`person_message_answer_result`."""

ASK_USER_PERSON_SAID_KEY = "person_said"
"""Where a person's ask_user message-answer wake payload carries the person's text (stripped of the ``__yield_`` control keys before the hook sees it)."""


def person_message_answer_result(text: "Any") -> "dict[str, Any]":
    """The exact result a person's ``ask_user`` message answer resumes with: ``{"answered": False, "person_said": <text>}``."""
    answered, person_said = ASK_USER_MESSAGE_ANSWER_KEYS
    return {answered: False, person_said: text}


# ===========================================================================
# Sentinels returned by yielding tools
# ===========================================================================


@dataclass(frozen=True)
class Yielded:
    """The sentinel a yielding tool returns instead of a normal result: the session is parked and the worker's lease
    released until the event ``event_key`` names fires or ``timeout`` elapses.

    Attributes
    ----------
    tool_name
        Stamped by the tool engine at park time (a tool does not set it), so the resume path finds the tool's ``resume``
        hook from the parked blob alone.
    event_key
        Routing key for the event bus. Conventional prefixes:

        * ``timer:{session_id}:{tool_call_id}``: the timer scheduler (:func:`timer_event_key`; an older park sits on
          ``timer:{tool_call_id}``).
        * ``ask_user:{session_id}:{tool_call_id}``: ``POST /v1/sessions/{id}/ask_user/respond``.
        * ``watch:{session_id}:{tool_call_id}``: the local filesystem watcher.
        * ``canvaswait:{session_id}:{tool_call_id}``: the event dispatcher delivers a ``canvas.event`` the wait asked
          for.
        * ``mcp_task:{server_id}:{task_id}``: the MCP server signals task completion.

        Inside a graph node the ``ask_user`` and ``canvaswait`` keys carry ``{node}`` (the fan-out instance id) before
        the
        call id, because two siblings can share a raw ``tool_call_id``.
    timeout
        Seconds until the turn resumes with a :class:`YieldTimeout` payload. ``None`` is no time limit.
    resume_metadata
        Opaque JSON-serialisable blob handed back to :meth:`resume`, usually the original arguments.
    """

    tool_name: str
    event_key: str
    timeout: float | None = None
    resume_metadata: dict[str, Any] = field(default_factory=dict)
    # Multi-event park: the full set of event keys the session waits on
    # (any one firing wakes it). None for the common single-event park,
    # which uses event_key alone.
    event_keys: list[str] | None = None

    def to_jsonable(self) -> dict[str, Any]:
        """Serialise for storage in the parked-state blob."""
        return {
            "tool_name": self.tool_name,
            "event_key": self.event_key,
            "timeout": self.timeout,
            "resume_metadata": dict(self.resume_metadata),
            "event_keys": self.event_keys,
        }

    @classmethod
    def from_jsonable(cls, data: dict[str, Any]) -> "Yielded":
        return cls(
            tool_name=data["tool_name"],
            event_key=data["event_key"],
            timeout=data.get("timeout"),
            resume_metadata=dict(data.get("resume_metadata") or {}),
            event_keys=data.get("event_keys"),
        )


#: The event-key prefixes of the parks that ask a PERSON to decide, with the turn-log ``yield_kind`` each is recorded
#: as. Every other key waits on something that needs no decision (a timer, a trigger, a remote task). One table for
#: the two readers that must agree on what a human gate is, the turn log's classifier in ``primer.session.dispatch``
#: and the agent loop's Stop handling, so a new gate kind cannot be added to one of them only.
YIELD_KIND_PREFIXES: tuple[tuple[str, str], ...] = (
    ("tool_approval:", "approval"),
    ("ask_user:", "ask_user"),
)


def asks_a_person(yielded: Yielded) -> bool:
    """True when ``yielded`` parks the session on a human decision (a tool approval or an answer to ask_user)."""
    key = yielded.event_key or ""
    return any(key.startswith(prefix) for prefix, _kind in YIELD_KIND_PREFIXES)


# ===========================================================================
# Synthetic resume payloads
# ===========================================================================


@dataclass(frozen=True)
class YieldTimeout:
    """Resume payload synthesised when a park with a time limit hits it.

    The resume path constructs this when the session's
    ``parked_until`` elapsed before the real event fired. The tool's
    :meth:`resume` hook sees this in place of the normal event
    payload and surfaces it as a tool result the agent can react to
    (typically ``{"timed_out": true, "elapsed_seconds": ...}``).
    """

    elapsed_seconds: float


@dataclass(frozen=True)
class YieldCancelled:
    """Resume payload synthesised when an operator cancels the yield.

    Distinct from cancel-session: cancel-session terminates the
    whole session (the tool's :meth:`resume` is never called).
    Cancel-yielded-tool only cancels the in-flight yield; the
    tool's :meth:`resume` returns a "cancelled" result and the
    agent's turn continues normally.

    Attributes
    ----------
    reason
        Operator-supplied reason string (or ``None``). Surfaced
        verbatim in the tool result so the agent can reflect on
        why the user cancelled.
    cancelled_at
        Timestamp the cancel signal was published.
    elapsed_seconds
        Time the park was alive before cancel — useful for the
        tool result so the agent has context on how long it waited.
    """

    reason: str | None
    cancelled_at: datetime
    elapsed_seconds: float


# ===========================================================================
# Per-call context injected into yielding tools
# ===========================================================================


@dataclass(frozen=True)
class ToolContext:
    """Per-call context the tool engine injects into a handler that declares the parameter.

    Attributes
    ----------
    tool_call_id
        Id of this tool invocation, from the LLM adapter. Stable across park and resume.
    session_id
        Owning session's id. ``None`` for chat-only invocations, which carry ``chat_id`` instead.
    workspace_id
        Workspace id when the session is workspace-bound; ``None`` for chat-only invocations.
    parked_at
        On resume, when the park was written; ``None`` on the initial call.
    chat_id
        Owning chat's id for chat-only invocations; ``None`` for session-bound invocations.
    inform
        Optional async sink for one-way inform delivery: takes the message, returns the number of destinations reached.
    graph_services
        GraphInvocationServices for invoke_graph; ``None`` outside a workspace-session dispatch. Typed ``Any`` to avoid
        an
        import cycle.
    initiated_by
        Whom the enclosing run acts for, so a tool that CREATES a session can stamp the child's ``initiated_by``.
        ``None``
        outside a workspace-session dispatch; the MCP session-create handler then uses the system principal and never
        makes
        up a ``user``.
    turn_no
        The OUTER turn's number, passed verbatim into a subagent's own ``run_agent_turn``: a nested call belongs to the
        outer turn, and another number would orphan its scoped ids from the records they pair with.
    principal
        The principal STRING the outer dispatch received, for a provider with a caller-aware policy; worker turns pass
        ``None``. A tool that runs another tool (:func:`primer.agent.inner_dispatch.dispatch_inner_tool`) hands THIS
        value
        on, never one a model chose.
    agent_id
        The agent the enclosing workspace session runs; ``None`` outside one. A tool that gates another tool hands it to
        the
        gate's :class:`~primer.agent.approval.ApprovalContext`, so a policy that reads ``input.agent_id`` decides the
        call
        as it decides the direct one.
    actor
        The innermost entity acting in the run (an agent, a sub-agent, a graph). With ``initiated_by`` it is the run's
        composite identity (:func:`primer.access.person.identity_doc`) in the approval input. It never adds access.
    """

    tool_call_id: str
    session_id: str | None
    workspace_id: str | None
    parked_at: datetime | None = None
    chat_id: str | None = None
    inform: Callable[[str], Awaitable[int]] | None = None
    graph_services: Any | None = None
    initiated_by: PrincipalRef | None = None
    turn_no: int | None = None
    principal: str | None = None
    agent_id: str | None = None
    actor: ActorRef | None = None


# ===========================================================================
# Control-flow exception (internal — escapes the LLM loop)
# ===========================================================================


#: The cancel reason the worker delivers to an execution whose lease it lost (``_CancelScope.cancel``): the
#: session may belong to another worker now, so the execution must not write to it on its way out.
CANCEL_REASON_PREEMPTED = "preempted"


_GATE_SCOPE: ContextVar[str | None] = ContextVar("primer_wait_key_scope", default=None)


def gate_scope() -> str | None:
    """The scope a wait key carries while a tool job runs its call, else ``None``."""
    return _GATE_SCOPE.get()


@contextmanager
def gate_scoped(scope: str) -> Iterator[None]:
    """Every wait key built inside carries ``scope``. Two jobs can repeat a raw tool call id (two agents, two copies of
    one graph), and a job that waits again can repeat an inner one."""
    token = _GATE_SCOPE.set(scope)
    try:
        yield
    finally:
        _GATE_SCOPE.reset(token)


def wait_key(prefix: str, owner_id: str | None, node_id: str | None, tool_call_id: str | None) -> str:
    """``{prefix}:{owner}[:{job scope}][:{graph node}]:{call}``, the key a wait parks on.

    The call id stays last: a graph resume reads it there."""
    middle = "".join(f":{part}" for part in (gate_scope(), node_id) if part is not None)
    return f"{prefix}:{owner_id}{middle}:{tool_call_id}"


def scoped_event_key(prefix: str, ctx: "ToolContext", node_id: str | None = None) -> str:
    """``{prefix}:{session_id}:{node}:{tool_call_id}`` (the node only inside a graph), the key a ``watch`` or ``evwait`` park waits on.

    A provider repeats ``call_0`` in every conversation and two fan-out siblings of one superstep can share one, so the graph node is folded in as
    ``timer_event_key`` and ``ask_user`` do. Outside a graph (``node_id`` None) the key is ``{prefix}:{session_id}:{tool_call_id}``, as it
    always was; a park written before this keeps the key it has (the waker reads the stored key).
    """
    return wait_key(prefix, ctx.session_id, node_id, ctx.tool_call_id)


def timer_event_key(ctx: "ToolContext", node_id: str | None = None) -> str:
    """The event key a timer park (``sleep``, a python tool's timer yield) waits on: ``timer:{session_id}:{tool_call_id}``.

    A provider repeats ``call_0``, ``call_1`` ... in every conversation, so a key made of the tool call id alone was shared by every session that slept under
    the same id, and one session's timer woke the others. The scope is the session id, else the chat id; a call with neither keeps the
    old key (there is nothing to wake). ``node_id`` is the graph node the call runs in (``current_graph_node_id()``, ``None`` outside a graph): two concurrent
    siblings of one superstep can share a raw provider id, so the node is folded in as ``ask_user``'s key does (``timer:{session_id}:{node}:{tool_call_id}``).
    A park written before this scoping keeps the key it has; the flip guards it by its deadline.
    """
    scope = ctx.session_id or ctx.chat_id
    if not scope:
        return f"timer:{ctx.tool_call_id}"
    return wait_key("timer", scope, node_id, ctx.tool_call_id)


class YieldToWorker(Exception):
    """Raised by the tool engine when it sees a :class:`Yielded`.

    Bubbles up through the LLM loop and the executor's ``invoke()`` to the worker, which parks the session and releases
    its lease. Agents never observe it: their call returns what :meth:`resume` produces.

    ``llm_messages`` holds the turn's assistant and tool-result messages so far. The executor's ``invoke`` stamps it on
    the way out; the assistant message that emitted the tool_use is not persisted yet, and without it the resume path
    would have nothing to pair the tool_result with.
    """

    def __init__(
        self,
        yielded: Yielded,
        *,
        tool_call_id: str,
        llm_messages: list | None = None,
    ) -> None:
        super().__init__(
            f"tool {yielded.tool_name!r} yielded; "
            f"event_key={yielded.event_key!r} "
            f"tool_call_id={tool_call_id!r}"
        )
        self.yielded = yielded
        self.tool_call_id = tool_call_id
        # The executor stamps in-progress turn messages here on the
        # way out (primer/agent/base.py). Default ``None`` lets
        # callers that raise directly leave it for the executor to
        # fill in.
        self.llm_messages: list | None = llm_messages
        # Unified nested-yield continuation stack. ALWAYS present (defaults
        # to an empty list) so callers can read/append ``yld.frames``
        # unconditionally. A nested invocation that re-raises this yield
        # (run_subagent / resume_subagent) prepends its own AgentFrame onto
        # this list; a session that yields directly leaves it empty.
        self.frames: list = []
        # The yield's place in the OUTERMOST in-process batch: ``completed_results`` are the answers before it and
        # ``remaining_calls`` the calls after it, not run, so a resume or a Stop can answer every call of the round
        # (``primer.agent.parked_round``). Stamped by ``primer.agent.loop._dispatch_tool_calls`` as the exception leaves
        # it; the outermost loop stamps last. ``tool_call_id`` cannot serve: for a nested yield it is the INNER call's
        # raw provider id, which can equal an earlier outer id.
        self.batch_index: int | None = None
        self.completed_results: list | None = None
        self.remaining_calls: list | None = None
        # The scoped ids of the TOOL_CALL records of ``remaining_calls`` (raw provider id -> scoped id), when the resume that
        # raised this knows them: a graph agent node's resume sets them for a pause in the SAME round it was finishing (the
        # parked call paused again, or a later call of the round asked to wait), so the node's re-park carries them. ``None``
        # otherwise (a first park, a new round of a continued turn), and the park's stash looks them up.
        self.remaining_scoped_call_ids: dict | None = None


class ToolWaitPark(Exception):
    """Raised when a batch of tool calls became independently claimable ``ToolCallTask`` rows instead of running
    in-process.

    Deliberately NOT a :class:`YieldToWorker` subclass: a generic ``except YieldToWorker`` would write single-call park
    state for a batch. A catch site without its own ``except ToolWaitPark`` arm fails loudly instead of parking wrong.

    ``event_key`` exists for parity with ``parked_event_key`` and for debugging. Nothing publishes to it, its tail has
    no single id form, and nothing may key on it; ``tool_wait_event_key`` is the functional key.

    ``llm_messages`` / ``frames`` are :class:`YieldToWorker`'s own fields, for the same reason.

    ``notifying_results``: ``(scoped_call_id, ToolResultPart)`` for each notifying call answered inline in the same
    batch. The handler creates a terminal row for each, so the resume coordinator reads one source: the batch's rows.

    ``call_ids``: ``{scoped_call_id: provider_raw_id}`` for every call. The raw provider id is the only one on the LLM
    wire, so every result is handed back to the model under it.
    """

    def __init__(
        self,
        *,
        outstanding_task_ids: list[str],
        event_key: str,
        llm_messages: list | None = None,
        notifying_results: "list[tuple[str, ToolResultPart]] | None" = None,
        call_ids: "dict[str, str] | None" = None,
        after: "dict[str, list[str]] | None" = None,
        repeatable: "set[str] | None" = None,
    ) -> None:
        super().__init__(
            f"tool batch parked as {len(outstanding_task_ids)} "
            f"claimed task(s); event_key={event_key!r}"
        )
        self.outstanding_task_ids = outstanding_task_ids
        # scoped call id -> the provider's raw id, for every call in the batch (claimable and notifying): the
        # only id the LLM knows a call by, carried to the rows so results are handed back under it.
        self.call_ids: dict[str, str] = dict(call_ids or {})
        # scoped call id -> the scoped ids of the same round its job waits for (a call that waits for nothing has no
        # entry), and the scoped ids whose job may run again after a worker died inside it. See primer.agent.job_plan.
        self.after: dict[str, list[str]] = dict(after or {})
        self.repeatable: set[str] = set(repeatable or ())
        self.event_key = event_key
        self.llm_messages: list | None = llm_messages
        self.frames: list = []
        self.notifying_results: "list[tuple[str, ToolResultPart]]" = (
            notifying_results or []
        )


__all__ = [
    "GATE_ID_KEY",
    "GATE_ID_PATTERN",
    "new_gate_id",
    "gate_id_of",
    "WAKE_GATE_ID_KEY",
    "WAKE_ENTRY_KEY",
    "WAKE_PARK_KEY",
    "entry_id_of",
    "with_wake_entry",
    "with_wake_gate",
    "wake_gate_id_of",
    "with_wake_park",
    "timer_event_key",
    "Yielded",
    "YieldTimeout",
    "YieldCancelled",
    "ToolContext",
    "YieldToWorker",
    "ToolWaitPark",
    "YIELD_KIND_PREFIXES",
    "asks_a_person",
]
