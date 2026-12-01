"""TurnLogEvent discriminated union + TurnLogRecord storage entity.

See ``docs/superpowers/specs/2026-06-05-per-session-turn-log-design.md``
for the full design. Six core kinds (started, completed, failed,
yielded, resumed, cancelled) carry the same shape across agent
sessions and graph nodes; two graph-only kinds (superstep_started,
superstep_ended) land in the graph-level file. ``phase`` (01a04d91-a7a0)
is a seventh core kind: one entry per agent_phase transition within a
turn (thinking/responding/executing/waiting), audited alongside the
WorkspaceSession row write and tap frame dispatch.run_one_session_turn
makes at the same moment.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, Field, TypeAdapter, model_serializer

from primer.model.common import Identifiable
from primer.model.problem_details import ProblemDetails


class TurnLogKind(str, Enum):
    STARTED = "started"
    COMPLETED = "completed"
    FAILED = "failed"
    YIELDED = "yielded"
    RESUMED = "resumed"
    CANCELLED = "cancelled"
    SUPERSTEP_STARTED = "superstep_started"
    SUPERSTEP_ENDED = "superstep_ended"
    PHASE = "phase"


class _TurnLogBase(BaseModel):
    """Common fields on every event."""

    seq: int = Field(
        ...,
        description="Per-file monotonic seq; writer-controlled.",
    )
    ts: datetime = Field(..., description="UTC event timestamp.")

    node_id: str | None = Field(default=None)
    iteration: int | None = Field(default=None)
    superstep_id: str | None = Field(default=None)

    turn_no: int | None = Field(default=None)


class TurnLogStarted(_TurnLogBase):
    kind: Literal[TurnLogKind.STARTED] = TurnLogKind.STARTED
    model: str | None = None
    input_message_count: int = 0


class TurnLogCompleted(_TurnLogBase):
    kind: Literal[TurnLogKind.COMPLETED] = TurnLogKind.COMPLETED
    duration_ms: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    finish_reason: str | None = None
    # The turn-continuation steps the turn spent (Agent.turn_continuation_steps):
    # how many times the model's final message was asked to justify the completion
    # condition before the turn may end. None when the gate never fired (off by
    # default). The JSONL serializer below omits the key entirely when it is None,
    # so the durable record stays byte-identical for turns the gate does not touch
    # (see the model_serializer on this class).
    continuations: int | None = None

    @model_serializer(mode="wrap", when_used="json")
    def _serialize_json(self, handler):
        # The writer emits every field as-is (the pre-existing optional fields
        # ship as null, and that shape must not change), but a NEW key on every
        # completed record - even with the gate off - would breach the
        # off-by-default byte-identity contract, so the key itself is dropped
        # from the JSON line when the gate never fired. Python-mode dumps keep
        # the field (None is the absent sentinel there, as elsewhere).
        data = handler(self)
        if isinstance(data, dict) and data.get("continuations") is None:
            data = {k: v for k, v in data.items() if k != "continuations"}
        return data


class TurnLogFailed(_TurnLogBase):
    kind: Literal[TurnLogKind.FAILED] = TurnLogKind.FAILED
    duration_ms: int = 0
    error: ProblemDetails


class TurnLogYielded(_TurnLogBase):
    kind: Literal[TurnLogKind.YIELDED] = TurnLogKind.YIELDED
    # "tool_wait" (01a0518b): a batch park across N independently-
    # claimable ToolCallTask rows, not a single Yielded sentinel - see
    # primer.model.yield_.ToolWaitPark's own docstring for why it is
    # structurally distinct from the other three kinds.
    yield_kind: Literal["ask_user", "subscribe_to_trigger", "approval", "tool_wait"]
    event_key: str


class TurnLogResumed(_TurnLogBase):
    kind: Literal[TurnLogKind.RESUMED] = TurnLogKind.RESUMED
    wait_ms: int = 0
    resume_kind: Literal["event_fired", "operator_resume", "timeout"]


class TurnLogCancelled(_TurnLogBase):
    kind: Literal[TurnLogKind.CANCELLED] = TurnLogKind.CANCELLED
    reason: str | None = None


class TurnLogPhase(_TurnLogBase):
    """agent_phase transition audit record (01a04d91-a7a0, PHASE 1 of the
    execution-lifecycle revamp). One per actual transition (thinking ->
    responding -> executing -> ... -> waiting), not per token - mirrors
    the row write and tap frame dispatch.run_one_session_turn makes at
    the same moment. ``turn_no`` (inherited from _TurnLogBase) is the
    fence a reader compares against the session row's own turn_no /
    WorkspaceSession.agent_phase_turn_no to ignore a stale entry."""

    kind: Literal[TurnLogKind.PHASE] = TurnLogKind.PHASE
    phase: Literal["thinking", "responding", "executing", "waiting"]


class TurnLogSuperstepStarted(_TurnLogBase):
    kind: Literal[TurnLogKind.SUPERSTEP_STARTED] = TurnLogKind.SUPERSTEP_STARTED
    ready_node_ids: list[str] = Field(default_factory=list)


class TurnLogSuperstepEnded(_TurnLogBase):
    kind: Literal[TurnLogKind.SUPERSTEP_ENDED] = TurnLogKind.SUPERSTEP_ENDED
    completed_node_ids: list[str] = Field(default_factory=list)
    failed_node_ids: list[str] = Field(default_factory=list)
    duration_ms: int = 0


TurnLogEvent = Annotated[
    TurnLogStarted | TurnLogCompleted | TurnLogFailed | TurnLogYielded | TurnLogResumed | TurnLogCancelled | TurnLogPhase | TurnLogSuperstepStarted | TurnLogSuperstepEnded,
    Field(discriminator="kind"),
]


_EVENT_ADAPTER: TypeAdapter[TurnLogEvent] = TypeAdapter(TurnLogEvent)


def parse_turn_log_event(data: dict[str, Any]) -> TurnLogEvent:
    """Parse a dict into the right TurnLogEvent subclass via discriminator."""
    return _EVENT_ADAPTER.validate_python(data)


class TurnLogRecord(Identifiable):
    """Storage entity for the StorageGraphExecutor variant.

    Mirrors the JSONL file shape but carries the parent's id (``run_id``)
    + optional ``node_id`` as separate columns so the query layer can
    index without parsing the payload blob.
    """

    run_id: str = Field(..., description="GraphThread.id or Session.id")
    node_id: str | None = Field(default=None)
    seq: int = Field(..., description="Per (run_id, node_id) monotonic.")
    kind: TurnLogKind
    iteration: int | None = None
    superstep_id: str | None = None
    payload: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Serialised TurnLogEvent excluding the common base fields. "
            "Parsed back into the right TurnLogEvent subclass on read."
        ),
    )
    created_at: datetime


__all__ = [
    "TurnLogKind",
    "TurnLogStarted",
    "TurnLogCompleted",
    "TurnLogFailed",
    "TurnLogYielded",
    "TurnLogResumed",
    "TurnLogCancelled",
    "TurnLogPhase",
    "TurnLogSuperstepStarted",
    "TurnLogSuperstepEnded",
    "TurnLogEvent",
    "TurnLogRecord",
    "parse_turn_log_event",
]
