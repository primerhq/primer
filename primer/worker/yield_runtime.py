"""Worker-side helpers for the yielding-tool park / resume flow.

Park-state serialisation into the session row's ``parked_state`` blob, resume-state rehydration, and classification of
the bus's two sentinel markers. No DB access here: callers thread the parked Session row through.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal, NamedTuple

from primer.common.log import redact_credentials
from primer.common.preview_allowlist import (
    _HIDDEN,
    _preview_stamp,
    scrub_args_for_display,
)
from primer.model.chat import ToolCallPart, ToolResultPart
from primer.model.yield_ import (
    YieldCancelled,
    YieldTimeout,
    Yielded,
    YieldToWorker,
    gate_id_of,
)


# Schema version for the parked_state blob. Bumped only on
# backwards-incompatible shape changes. The rehydrate helper rejects
# unknown versions loudly so a future runtime can't silently misread
# old parks.
PARKED_STATE_SCHEMA_VERSION = 1


# Marker keys placed inside resume_event_payload by the timeout
# sweeper / cancel-yielded-tool API. The runtime detects these and
# routes to the matching synthetic resume payload.
_YIELD_TIMEOUT_KEY = "__yield_timeout__"
_YIELD_CANCELLED_KEY = "__yield_cancelled__"


# ===========================================================================
# Serialisation
# ===========================================================================


@dataclass(frozen=True)
class ParkedState:
    """Structured view of the JSONB blob stored under sessions.parked_state.

    ``llm_messages`` runs up to and including the assistant message with the yielding call. ``turn_no`` is reused on
    resume (the resumed turn continues the parked one). ``resume_event_payload`` is ``None`` until the park is flipped
    to resumable; its marker keys trigger the synthetic paths (:func:`classify_resume_payload`).
    """

    yielded: Yielded
    llm_messages: list[dict[str, Any]]
    turn_no: int
    started_at: datetime
    tool_call_id: str | None = None
    resume_event_payload: dict[str, Any] | None = None
    # Set when a graph-bound session parks at a ToolCall approval gate: the JSON-able payload of
    # :meth:`Graph.snapshot_state`, so any worker can rehydrate the graph executor on resume. ``None`` for agent-bound
    # parks (their continuation runs through the LLM history alone).
    graph_checkpoint: dict[str, Any] | None = None
    # ``frames``: the continuation stack, root first; ``from_jsonable`` synthesises a one-frame stack for a flat park of
    # an older runtime. ``binding_epoch``: the session's AT PARK TIME, so a resume voids itself if a switch applied
    # meanwhile. ``client_tools_attached``: frozen so a fenced resume rebuilds the SAME toolset after the attachment TTL
    # expired. All three are read tolerantly, for blobs written before them.
    client_tools_attached: bool = False
    binding_epoch: int | None = None
    frames: list = field(default_factory=list)
    # Graph parks only: the per-node tool-call-seq high-water mark. A resumed drain that mints more scoped ids must seed
    # from it, or it re-mints ids this SAME turn_no already used (turn_no does not bump until release). ``None`` on
    # older blobs.
    node_tool_call_seq: dict[str, int] | None = None
    schema_version: int = PARKED_STATE_SCHEMA_VERSION
    # The scoped id (``node:tool:turn_no:seq``) of the durable TOOL_CALL record this park answers, not the raw provider
    # ``tool_call_id`` above (right for the LLM context, never what record pairing keys on). Every repark carries it
    # forward. ``None`` (old blobs, or a failed lookup) makes the resume write fall back to the raw id.
    scoped_tool_call_id: str | None = None
    # The round the park left unfinished: the results of calls BEFORE the parked one (already recorded), the calls AFTER
    # it (not run), and their scoped record ids. The resume runs the rest and answers EVERY call of the round in one
    # tool message. ``None`` on old blobs, whose round is empty.
    completed_results: list[dict[str, Any]] | None = None
    remaining_calls: list[dict[str, Any]] | None = None
    remaining_scoped_call_ids: dict[str, str] | None = None
    # The parked turn's queued soft-compaction edits and live numbering, restored into the resume's fresh executor so
    # its commit interleaves the records and the next turn reproduces the numbering. ``None`` when there was no queued
    # edit, and on old blobs.
    soft_state: dict[str, Any] | None = None

    def to_jsonable(self) -> dict[str, Any]:
        """Render to a JSON-safe dict for persistence in sessions.data."""
        # Lazy import: frames.py imports from this module, so a top-level
        # import would create a cycle.
        from primer.worker.frames import frames_to_jsonable
        return {
            "schema_version": self.schema_version,
            "tool_call_id": self.tool_call_id,
            "scoped_tool_call_id": self.scoped_tool_call_id,
            "yielded": self.yielded.to_jsonable(),
            "llm_messages": list(self.llm_messages),
            "turn_no": self.turn_no,
            "binding_epoch": self.binding_epoch,
            "client_tools_attached": self.client_tools_attached,
            "started_at": self.started_at.isoformat(),
            "resume_event_payload": (
                dict(self.resume_event_payload)
                if self.resume_event_payload is not None
                else None
            ),
            "graph_checkpoint": (
                dict(self.graph_checkpoint)
                if self.graph_checkpoint is not None
                else None
            ),
            "frames": frames_to_jsonable(self.frames),
            "node_tool_call_seq": (
                dict(self.node_tool_call_seq)
                if self.node_tool_call_seq is not None
                else None
            ),
            "completed_results": _list_or_none(self.completed_results),
            "remaining_calls": _list_or_none(self.remaining_calls),
            "remaining_scoped_call_ids": (
                dict(self.remaining_scoped_call_ids)
                if self.remaining_scoped_call_ids is not None
                else None
            ),
            "soft_state": (
                dict(self.soft_state) if self.soft_state is not None else None
            ),
        }

    @classmethod
    def from_jsonable(cls, data: dict[str, Any]) -> "ParkedState":
        version = data.get("schema_version", PARKED_STATE_SCHEMA_VERSION)
        if version != PARKED_STATE_SCHEMA_VERSION:
            # Loud fail: better than silently mis-rehydrating an
            # old park whose layout doesn't match what we expect.
            raise ValueError(
                f"unknown parked_state schema_version {version!r}; "
                f"this runtime understands {PARKED_STATE_SCHEMA_VERSION}"
            )
        missing = {"yielded", "llm_messages", "turn_no", "started_at"} - set(data)
        if missing:
            # A corrupt / truncated blob: a clear ValueError beats a bare
            # KeyError so the resume path's guard logs an actionable reason.
            raise ValueError(
                f"parked_state blob missing required keys: {sorted(missing)}"
            )
        # Lazy import: frames.py imports from this module (cycle avoidance).
        from primer.worker.frames import (
            GraphFrame,
            frames_from_jsonable,
        )

        yielded = Yielded.from_jsonable(data["yielded"])
        llm_messages = list(data["llm_messages"])
        tool_call_id = data.get("tool_call_id")
        graph_checkpoint = (
            dict(data["graph_checkpoint"])
            if data.get("graph_checkpoint") is not None
            else None
        )

        raw_frames = data.get("frames")
        if raw_frames:
            frames = frames_from_jsonable(raw_frames)
        elif yielded.tool_name == "invoke_graph" or graph_checkpoint is not None:
            # Back-compat shim for an invoke_graph park with no ``frames`` key: reconstruct the single GraphFrame the
            # invoke_graph resume path expects.
            md = yielded.resume_metadata or {}
            frames = [
                GraphFrame(
                    graph_id=md.get("graph_id"),
                    gsid=md.get("sub_gsid"),
                    checkpoint=graph_checkpoint,
                    # tool_call_id = the AGENT's invoke_graph call id (the
                    # park's own tool_call_id); node_tcid = the child graph's
                    # parked-node id (the resumed_tcid).
                    tool_call_id=tool_call_id,
                    node_tcid=md.get("child_tcid"),
                )
            ]
        else:
            # An OLD agent park (or a session that yielded directly) carries
            # NO nested-invocation frames: the session's own turn lives in
            # ``llm_messages``, not in a frame. Shim to an EMPTY stack so the
            # resume path routes through the existing per-tool_name switch.
            frames = []

        return cls(
            yielded=yielded,
            llm_messages=llm_messages,
            turn_no=int(data["turn_no"]),
            binding_epoch=(
                int(data["binding_epoch"])
                if data.get("binding_epoch") is not None
                else None
            ),
            client_tools_attached=bool(data.get("client_tools_attached", False)),
            started_at=_parse_iso(data["started_at"]),
            tool_call_id=tool_call_id,
            resume_event_payload=(
                dict(data["resume_event_payload"])
                if data.get("resume_event_payload") is not None
                else None
            ),
            graph_checkpoint=graph_checkpoint,
            frames=frames,
            schema_version=version,
            scoped_tool_call_id=data.get("scoped_tool_call_id"),
            node_tool_call_seq=(
                dict(data["node_tool_call_seq"])
                if data.get("node_tool_call_seq") is not None
                else None
            ),
            # Absent in a blob written before the round was carried: None, an empty round. A value of the wrong type (a
            # damaged blob) is None too, so the park loads as one from before; ``ParkedRound.from_record`` judges the
            # elements and treats a round it cannot read as empty.
            completed_results=_list_or_none(data.get("completed_results")),
            remaining_calls=_list_or_none(data.get("remaining_calls")),
            remaining_scoped_call_ids=_dict_or_none(data.get("remaining_scoped_call_ids")),
            # Absent in a blob written before the state was carried, and for a park whose turn queued no edit: None, the
            # resume writes the turn's messages alone. A value of the wrong type (a damaged blob) is None too.
            soft_state=_dict_or_none(data.get("soft_state")),
        )


def _list_or_none(value: Any) -> "list[Any] | None":
    """A copy of a stored list field; ``None`` for a park written before the field existed, and for a value that is not a list (a damaged blob)."""
    return list(value) if isinstance(value, list) else None


def _dict_or_none(value: Any) -> "dict[str, Any] | None":
    """A copy of a stored mapping field; ``None`` for a park written before the field existed, and for a value that is not a dict (a damaged blob)."""
    return dict(value) if isinstance(value, dict) else None


def stamp_parked_at(yielded: Yielded, parked_at: datetime) -> Yielded:
    """``yielded`` with ``resume_metadata["parked_at_iso"]`` stamped, as every park writes it: the resume hook computes how long the call waited
    from it without a separate read. A first park (``primer.session.dispatch``) and the resume re-parks share it."""
    resume_metadata = dict(yielded.resume_metadata)
    resume_metadata["parked_at_iso"] = parked_at.isoformat()
    return type(yielded)(
        tool_name=yielded.tool_name,
        event_key=yielded.event_key,
        timeout=yielded.timeout,
        resume_metadata=resume_metadata,
        event_keys=getattr(yielded, "event_keys", None),
    )


def resume_failure_result(
    *, tool_call_id: str, tool_name: str, exc: BaseException,
) -> ToolResultPart:
    """Build the shared fail-closed, credential-redacted resume result."""
    return ToolResultPart(
        id=tool_call_id,
        output=json.dumps({
            "is_error": True,
            "reason": (
                f"resume failed: {type(exc).__name__}: "
                f"{redact_credentials(str(exc))}"
            ),
            "tool_name": tool_name,
        }),
        error=True,
    )


# ===========================================================================
# Tool-wait batch park state
# ===========================================================================


TOOL_WAIT_PARKED_STATE_KIND = "tool_wait"


@dataclass(frozen=True)
class ToolWaitParkedState:
    """Structured view of a tool_wait park's ``parked_state`` blob: a separate shape from :class:`ParkedState`, with no
    ``Yielded``.

    ``outstanding_task_ids`` and ``notifying_task_ids`` are kept apart so the resume fetches each sibling by id.
    ``llm_messages`` carries the assistant message with the tool_use parts, not yet persisted. ``graph_checkpoint`` is
    set only for a graph-bound park.
    """

    outstanding_task_ids: list[str]
    notifying_task_ids: list[str]
    event_key: str
    llm_messages: list[dict[str, Any]]
    turn_no: int
    started_at: datetime
    graph_checkpoint: dict[str, Any] | None = None
    # Mirrors ParkedState.node_tool_call_seq: a resumed node that dispatches a FURTHER tool_calls_as_claims round before
    # finishing must not re-mint a scoped id the pre-park turn used for this turn_no. None (chat/workspace surface, or a
    # graph park with no prior mints) skips seeding.
    node_tool_call_seq: dict[str, int] | None = None
    # Mirrors ParkedState.soft_state: the parked turn's queued context edits and live numbering, restored by the resume
    # before its commit writes the records interleaved with the turn's messages. ``None`` for a park whose turn queued
    # no edit, and for a blob written before the field existed.
    soft_state: dict[str, Any] | None = None

    def to_jsonable(self) -> dict[str, Any]:
        return {
            "kind": TOOL_WAIT_PARKED_STATE_KIND,
            "outstanding_task_ids": list(self.outstanding_task_ids),
            "notifying_task_ids": list(self.notifying_task_ids),
            "event_key": self.event_key,
            "llm_messages": list(self.llm_messages),
            "turn_no": self.turn_no,
            "started_at": self.started_at.isoformat(),
            "graph_checkpoint": (
                dict(self.graph_checkpoint)
                if self.graph_checkpoint is not None else None
            ),
            "node_tool_call_seq": (
                dict(self.node_tool_call_seq)
                if self.node_tool_call_seq is not None else None
            ),
            "soft_state": (
                dict(self.soft_state) if self.soft_state is not None else None
            ),
        }

    @classmethod
    def from_jsonable(cls, data: dict[str, Any]) -> "ToolWaitParkedState":
        if data.get("kind") != TOOL_WAIT_PARKED_STATE_KIND:
            raise ValueError(
                f"not a tool_wait parked_state blob: kind={data.get('kind')!r}"
            )
        missing = {"outstanding_task_ids", "event_key", "llm_messages", "turn_no", "started_at"} - set(data)
        if missing:
            raise ValueError(
                f"tool_wait parked_state blob missing required keys: {sorted(missing)}"
            )
        return cls(
            outstanding_task_ids=list(data["outstanding_task_ids"]),
            notifying_task_ids=list(data.get("notifying_task_ids") or []),
            event_key=data["event_key"],
            llm_messages=list(data["llm_messages"]),
            turn_no=int(data["turn_no"]),
            started_at=_parse_iso(data["started_at"]),
            graph_checkpoint=(
                dict(data["graph_checkpoint"])
                if data.get("graph_checkpoint") is not None else None
            ),
            node_tool_call_seq=(
                dict(data["node_tool_call_seq"])
                if data.get("node_tool_call_seq") is not None else None
            ),
            # Absent in a blob written before the state was carried: None, the resume writes the turn's messages alone.
            soft_state=_dict_or_none(data.get("soft_state")),
        )


# ===========================================================================
# Resume payload classification
# ===========================================================================


@dataclass(frozen=True)
class ResumePayload:
    """What :func:`classify_resume_payload` produces: an event dict, a :class:`YieldTimeout` or a
    :class:`YieldCancelled`, plus the elapsed seconds since park.
    """

    payload: dict[str, Any] | YieldTimeout | YieldCancelled
    elapsed_seconds: float


def classify_resume_payload(
    parked_state: ParkedState,
    *,
    parked_at: datetime,
    now: datetime | None = None,
) -> ResumePayload:
    """Decide which payload to feed the tool's resume hook from ``parked_state.resume_event_payload``'s two marker keys.

    ``parked_at`` is passed in because callers have it as a typed Session field; ``now`` is for tests.

    Raises
    ------
    ValueError
        If ``resume_event_payload`` is ``None`` (the park is not resumable yet).
    """
    if parked_state.resume_event_payload is None:
        raise ValueError(
            "classify_resume_payload called before resume_event_payload "
            "was set — the park is still in 'parked' state, not "
            "'resumable'"
        )
    return classify_marker_payload(
        parked_state.resume_event_payload, parked_at=parked_at, now=now,
    )


def classify_marker_payload(
    raw: dict[str, Any],
    *,
    parked_at: datetime,
    now: datetime | None = None,
) -> ResumePayload:
    """Classify one raw stored resume payload (timeout, cancel or a real reply), so the multi-event drain gives each
    node the same typed instances as the single-event path: a hook that uses ``isinstance`` would take a marker dict for
    a reply.

    A marker is recognised by its KEY being present, whatever its value. A real reply comes back without the internal
    control keys (``__yield_*``, ``cancelled_at``); ``raw`` is not modified.
    """
    current = now or datetime.now(timezone.utc)
    elapsed = (current - parked_at).total_seconds()

    if _YIELD_TIMEOUT_KEY in raw:
        return ResumePayload(
            payload=YieldTimeout(elapsed_seconds=elapsed),
            elapsed_seconds=elapsed,
        )

    if _YIELD_CANCELLED_KEY in raw:
        cancelled_at_iso = raw.get("cancelled_at")
        cancelled_at = (
            _parse_iso(cancelled_at_iso)
            if cancelled_at_iso
            else current
        )
        return ResumePayload(
            payload=YieldCancelled(
                reason=raw.get("reason"),
                cancelled_at=cancelled_at,
                elapsed_seconds=elapsed,
            ),
            elapsed_seconds=elapsed,
        )

    # Real event payload: strip the primer-internal control keys if
    # the publisher happened to include them, then pass through.
    payload = {
        k: v for k, v in raw.items()
        if not k.startswith("__yield_") and k != "cancelled_at"
    }
    return ResumePayload(payload=payload, elapsed_seconds=elapsed)


# ===========================================================================
# Publishers' payload helpers
# ===========================================================================


def make_timeout_payload() -> dict[str, Any]:
    """Build the marker payload the timeout sweeper publishes.

    Tiny convenience so the sweeper doesn't have to know the marker
    key by string.
    """
    return {_YIELD_TIMEOUT_KEY: True}


def is_timeout_payload(payload: Any) -> bool:
    """Whether ``payload`` is the timeout marker :func:`make_timeout_payload` builds.

    Recognised by the PRESENCE of its key, as :func:`classify_marker_payload` reads it: a payload the classifier will deliver to the hook as a timeout must be one
    the wake fence judges as a timeout, whatever value the key holds.
    """
    return isinstance(payload, dict) and _YIELD_TIMEOUT_KEY in payload


def make_cancelled_payload(
    *,
    reason: str | None,
    cancelled_at: datetime | None = None,
) -> dict[str, Any]:
    """Build the marker payload the cancel-yielded-tool API publishes."""
    at = cancelled_at or datetime.now(timezone.utc)
    return {
        _YIELD_CANCELLED_KEY: True,
        "reason": reason,
        "cancelled_at": at.isoformat(),
    }


def reply_payloads_equal(
    a: dict[str, Any] | None,
    b: dict[str, Any] | None,
) -> bool:
    """Whether two stored reply payloads carry the same reply (``None`` equals ``{}``).

    A cancel compares by its reason only (``cancelled_at`` is stamped when the marker is built) and a timeout by its
    key. Compared with :func:`primer.storage._patch.json_equal`, the rule a storage ``where`` uses (``True`` is not
    ``1``, ``1`` equals ``1.0``), so the two cannot disagree.
    """
    # Lazy: this module imports only model modules at load time.
    from primer.storage._patch import json_equal

    return json_equal(_reply_identity(a), _reply_identity(b))


def _reply_identity(payload: dict[str, Any] | None) -> dict[str, Any]:
    """The normal form :func:`reply_payloads_equal` compares."""
    p = dict(payload or {})
    if _YIELD_TIMEOUT_KEY in p:
        return {_YIELD_TIMEOUT_KEY: True}
    if _YIELD_CANCELLED_KEY in p:
        return {_YIELD_CANCELLED_KEY: True, "reason": p.get("reason")}
    return p


# ===========================================================================
# Internals
# ===========================================================================


def _parse_iso(value: str) -> datetime:
    """Parse an ISO-8601 timestamp, defaulting to UTC if no tz.

    Postgres' ``timestamptz`` round-trips as a tz-aware ISO string,
    so the fallback is defensive (e.g. for test fixtures).
    """
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# ===========================================================================
# Tool-approval resume path
# ===========================================================================


class ApprovalClassification(NamedTuple):
    """Return shape of :func:`classify_approval_payload`, a 3-element NamedTuple so a stale 2-target unpack fails
    loudly.

    ``kind`` says why a ``rejected`` decision was made: ``rejected`` (an explicit no, or a malformed payload, which
    fails closed), ``timeout`` or ``cancelled``; ``None`` when approved.
    """

    decision: str
    reason: str | None
    kind: Literal["rejected", "timeout", "cancelled"] | None


def classify_approval_payload(
    payload: "dict[str, Any] | YieldTimeout | YieldCancelled | Any",
) -> ApprovalClassification:
    """Classify a resume payload into ``(decision, reason, kind)``, the single rule for agent and graph approval
    resumes.

    A timeout or cancellation is a rejection with a canned reason; anything malformed fails closed to a rejection. It
    also reads the RAW marker dict: the multi-event drain replays payloads as plain dicts, which would otherwise
    classify a timeout as malformed.
    """
    if isinstance(payload, YieldTimeout):
        return ApprovalClassification("rejected", "timed-out", "timeout")
    if isinstance(payload, YieldCancelled):
        return ApprovalClassification(
            "rejected", payload.reason or "cancelled", "cancelled",
        )
    if isinstance(payload, dict):
        if payload.get(_YIELD_TIMEOUT_KEY):
            return ApprovalClassification("rejected", "timed-out", "timeout")
        if payload.get(_YIELD_CANCELLED_KEY):
            return ApprovalClassification(
                "rejected", payload.get("reason") or "cancelled", "cancelled",
            )
        raw = payload.get("decision")
        reason = payload.get("reason")
        if raw == "approved":
            return ApprovalClassification("approved", reason, None)
        if raw == "rejected":
            return ApprovalClassification("rejected", reason, "rejected")
        return ApprovalClassification(
            "rejected", "malformed approval payload (missing decision)",
            "rejected",
        )
    return ApprovalClassification(
        "rejected", "malformed approval payload (non-dict)", "rejected",
    )


async def _resume_tool_approval(
    *,
    blob: dict,
    payload: "dict | YieldTimeout | YieldCancelled | Any",
    tool_manager: Any,
    principal: str | None = None,
) -> ToolResultPart:
    """Resume a run parked on a tool-approval gate: re-dispatch the original call on approval, else an error result
    (fail-closed). The agent session and a graph's agent node both use it.

    A ``call_tool`` park's inner tool is re-run by :func:`resume_call_tool_dispatch`; a pause inside that re-run bubbles
    up so the caller can persist the continuation stack. ``tool_manager.execute(..., bypass_approval=True)`` is called
    only on approval. ``principal`` is the resumed RUN's own, never a value stored with the park.
    """
    from primer.agent.stoppable_call import run_under_stop        # function-local: see the import below

    metadata = (blob.get("yielded") or {}).get("resume_metadata") or {}
    original_raw = metadata.get("original_call") or {}
    original_call = ToolCallPart(
        id=original_raw.get("id", "unknown"),
        name=original_raw.get("name", "unknown"),
        arguments=original_raw.get("arguments") or {},
    )

    decision, reason, _kind = classify_approval_payload(payload)

    if decision == "approved":
        # ``system__call_tool`` parks the INNER (toolset_id, tool_name), which may not be on the agent's tool surface,
        # so it is dispatched through the owning toolset provider by ``dispatch_inner_tool``. A principal stored by an
        # older park is never read.
        async def approved_call() -> ToolResultPart:
            via = metadata.get("via_call_tool")
            if via is not None:
                return await resume_call_tool_dispatch(
                    via=via,
                    original_call=original_call,
                    tool_manager=tool_manager,
                    principal=principal,
                )
            # ``principal`` only when the run has one: a manager stand-in written before it existed takes no such argument.
            return await tool_manager.execute(
                original_call, bypass_approval=True, **({"principal": principal} if principal is not None else {}),
            )

        result = await run_under_stop(
            approved_call, name=original_call.name, interruptible=lambda: tool_manager.is_interruptible_call(original_call),
        )
        if result is None:
            from primer.agent.loop import _PARK_STOPPED_REFUSAL

            return ToolResultPart(id=original_call.id, output=_PARK_STOPPED_REFUSAL, error=True)
        return result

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


async def resume_call_tool_dispatch(
    *,
    via: dict[str, Any],
    original_call: ToolCallPart,
    tool_manager: Any,
    principal: str | None = None,
) -> ToolResultPart:
    """Dispatch an approved ``call_tool`` inner tool via its toolset provider, as the resumed run.

    The provider gets ``tool_manager.context_for(call.id)``, the RESUMED run's identity, never one stored with the park
    (without one, an unattributed user). The inner tool's ``required_role`` is checked again: the approval decided about
    the call, not who may make it. A pause (:class:`~primer.model.yield_.YieldToWorker`) propagates; any other failure
    fails closed to an error result.
    """
    # Function-local: primer.agent imports the executors and their transitive graph, and this module is imported by light ones (the timeout
    # sweeper's tasks, the yields router), which must not pull it in.
    from primer.agent.inner_dispatch import dispatch_inner_tool

    registry = getattr(tool_manager, "_provider_registry", None)
    toolset_id = via.get("toolset_id")
    if registry is None or not toolset_id:
        return ToolResultPart(
            id=original_call.id,
            output=json.dumps({
                "is_error": True,
                "reason": "call_tool resume: provider registry unavailable",
                "tool_name": original_call.name,
            }),
            error=True,
        )
    context_for = getattr(tool_manager, "context_for", None)
    try:
        provider = await registry.get_toolset(toolset_id)
        result = await dispatch_inner_tool(
            provider=provider,
            toolset_id=toolset_id,
            tool_name=original_call.name,
            arguments=original_call.arguments,
            # An approved re-run is a use like the first: a toolset or tool the person lost since is refused.
            storage_provider=getattr(registry, "storage_provider", None),
            ctx=(
                None if context_for is None
                else context_for(original_call.id, principal=principal) if principal is not None
                else context_for(original_call.id)
            ),
        )
    except YieldToWorker:
        # A pause, not a failure: the caller parks it again (see above).
        raise
    except Exception as exc:  # noqa: BLE001 - fail-closed synthesis
        return ToolResultPart(
            id=original_call.id,
            output=json.dumps({
                "is_error": True,
                "reason": f"call_tool resume failed: {type(exc).__name__}: {redact_credentials(str(exc))}",
                "tool_name": original_call.name,
            }),
            error=True,
        )
    return ToolResultPart(
        id=original_call.id,
        output=result.output,
        error=result.is_error,
    )


# ===========================================================================
# Post-park channel dispatch
# ===========================================================================


from primer.model.envelope import PromptEnvelope


def _build_prompt_envelope(
    *,
    kind: str,
    workspace_id: str,
    session_id: str,
    fallback_tool_call_id: str,
    metadata: dict[str, Any],
    workspace_name: str | None = None,
    session_label: str | None = None,
) -> "PromptEnvelope | None":
    """Build the channel PromptEnvelope for one parked human-interaction; ``None`` for tools not forwarded to channels.

    """
    metadata = metadata or {}
    if kind == "ask_user":
        return PromptEnvelope(
            kind="ask_user",
            workspace_id=workspace_id,
            session_id=session_id,
            tool_call_id=fallback_tool_call_id,
            prompt=metadata.get("prompt", ""),
            response_schema=metadata.get("response_schema"),
            choices=None,
            timeout_at_iso=None,
            workspace_name=workspace_name,
            session_label=session_label,
            gate_id=gate_id_of(metadata),
            ask_choices=metadata.get("choices"),
            ask_multiple=bool(metadata.get("multiple", False)),
            ask_allow_other=bool(metadata.get("allow_other", True)),
        )
    if kind == "_approval":
        original = metadata.get("original_call") or {}
        gate_reason = metadata.get("gate_reason")
        # The prompt (and the structured tool_args) draw only what the approval allowlist names: the stamp the park
        # wrote into resume_metadata["preview"], else the default rule (the same policy the console applies, in one
        # place). The decision round-trip reads the ORIGINAL arguments from the park, never from what was posted, so
        # withholding a value here changes nothing downstream.
        shown_args, _withheld = scrub_args_for_display(
            original.get("arguments"), _preview_stamp(metadata)
        )
        if isinstance(shown_args, dict):
            tool_args, prompt_args = shown_args, shown_args
        elif shown_args in (None, ""):
            tool_args, prompt_args = None, {}
        else:                                    # a bare value no path can name: withheld whole
            tool_args, prompt_args = None, _HIDDEN
        prompt = (
            f"Approve {original.get('name', '<unknown>')}"
            f"({prompt_args})?"
        )
        if gate_reason:
            prompt += f"\nReason: {gate_reason}"
        return PromptEnvelope(
            kind="tool_approval",
            workspace_id=workspace_id,
            session_id=session_id,
            tool_call_id=original.get("id") or fallback_tool_call_id,
            prompt=prompt,
            response_schema=None,
            choices=["Approve", "Reject"],
            timeout_at_iso=None,
            tool_name=original.get("name"),
            tool_args=tool_args,
            workspace_name=workspace_name,
            session_label=session_label,
            gate_id=gate_id_of(metadata),
        )
    return None


async def _resolve_files_to_media(
    *, workspace_registry, artifact_registry, workspace_id, files, session_id: str | None = None,
) -> "list[dict] | None":
    """Read ask_user/inform workspace files into artifact-backed media part
    dicts for a PromptEnvelope. None when files/registries are missing, or
    when reading them fails (logged at ERROR with the session id: the prompt
    is worth more than its attachment, so the caller sends it without media)."""
    import logging
    if not files or workspace_registry is None or artifact_registry is None:
        return None
    from primer.channel.media import media_from_workspace_files
    try:
        workspace = await workspace_registry.get_workspace(workspace_id)
        store = await artifact_registry.get_default()
    except Exception:
        logging.getLogger(__name__).warning(
            "ask_user files: workspace/artifact resolve failed")
        return None
    try:
        parts = await media_from_workspace_files(workspace, store, files)
        return [p.model_dump(mode="json") for p in parts] or None
    except Exception:
        logging.getLogger(__name__).exception(
            "ask_user files for session %s could not be read into media; sending the prompt without them", session_id,
        )
        return None


async def _dispatch_to_channels(
    *,
    dispatcher,
    session,
    yielded,
    workspace_registry=None,
    artifact_registry=None,
    workspace_name: str | None = None,
    session_label: str | None = None,
) -> None:
    """Fan a parked-on-user-input session out to every channel of its workspace.

    Awaited on the lease-holding turn so delivery is attempted before the lease drops. BEST EFFORT: it never raises,
    because the park is already decided; an unreadable attachment is dropped and an unbuildable envelope sends nothing.
    """
    import logging
    if dispatcher is None:
        return
    metadata = yielded.resume_metadata or {}
    try:
        envelope = _build_prompt_envelope(
            kind=yielded.tool_name,
            workspace_id=session.workspace_id,
            session_id=session.id,
            fallback_tool_call_id=_tool_call_id_from_event_key(yielded.event_key),
            metadata=metadata,
            workspace_name=workspace_name,
            session_label=session_label,
        )
    except Exception:
        logging.getLogger(__name__).exception(
            "channel prompt envelope for session %s could not be built; no prompt is sent", session.id,
        )
        return
    if envelope is None:
        return
    # Attach any ask_user `files` as media (read from the workspace + stored).
    if envelope.kind == "ask_user" and metadata.get("files"):
        envelope.media = await _resolve_files_to_media(
            workspace_registry=workspace_registry,
            artifact_registry=artifact_registry,
            workspace_id=session.workspace_id,
            files=metadata.get("files"),
            session_id=session.id,
        )
    try:
        await dispatcher.dispatch_prompt(envelope=envelope, session=session)
    except Exception:
        logging.getLogger(__name__).exception(
            "_dispatch_to_channels failed for session %s", session.id,
        )


async def dispatch_park_prompts(
    *,
    dispatcher,
    session,
    yielded: Yielded,
    graph_checkpoint: dict[str, Any] | None,
    workspace_registry=None,
    artifact_registry=None,
    workspace_name: str | None = None,
    session_label: str | None = None,
) -> None:
    """The channel prompts of a new wait: one for the call, or one per pending node of a graph that waits on several keys.

    Sent by the turn that parks a session and by the job that keeps its own gate, once each. Never raises.
    """
    if getattr(yielded, "event_keys", None) and graph_checkpoint:
        await _dispatch_to_channels_multi(
            dispatcher=dispatcher,
            workspace_id=session.workspace_id,
            session_id=session.id,
            pending=merge_pending_dispatch(graph_checkpoint),
            already_sent=set(),
            workspace_name=workspace_name,
            session_label=session_label,
            session=session,
        )
        return
    await _dispatch_to_channels(
        dispatcher=dispatcher,
        session=session,
        yielded=yielded,
        workspace_registry=workspace_registry,
        artifact_registry=artifact_registry,
        workspace_name=workspace_name,
        session_label=session_label,
    )


def merge_pending_dispatch(checkpoint: dict[str, Any]) -> list[dict[str, Any]]:
    """Build the full per-node channel-dispatch list for a parked graph.

    ``pending_dispatch`` holds only tool-call nodes (the graph's ``tool_id`` cannot be recomputed here); agent yields
    come from ``pending_agent_yields``. Older checkpoints repeat them, which the dispatcher dedups by ``(node_id,
    tool_call_id)``.
    """
    stored = list(checkpoint.get("pending_dispatch") or [])
    derived = [
        {
            "kind": ay.get("tool_name", ""),
            "node_id": ay.get("node_id"),
            "tool_call_id": ay.get("tool_call_id"),
            "resume_metadata": dict(ay.get("resume_metadata") or {}),
        }
        for ay in (checkpoint.get("pending_agent_yields") or [])
    ]
    return stored + derived


async def _dispatch_to_channels_multi(
    *,
    dispatcher,
    workspace_id: str,
    session_id: str,
    pending: list[dict[str, Any]],
    already_sent: set[tuple[str | None, str]],
    workspace_name: str | None = None,
    session_label: str | None = None,
    session=None,
) -> set[tuple[str | None, str]]:
    """Send one channel prompt per pending node of a multi-event graph park, and return the pairs already sent, so a
    re-park does not re-send. Never raises.

    Deduped by ``(node_id, tool_call_id)``, not ``tool_call_id``: fan-out siblings can share a raw id, and one prompt
    would silently be dropped. An older entry with no ``node_id`` dedups by ``tool_call_id``.
    """
    import logging
    if dispatcher is None:
        return set(already_sent)
    sent = set(already_sent)
    for p in pending:
        tcid = p.get("tool_call_id")
        if not tcid:
            continue
        key = (p.get("node_id"), tcid)
        if key in sent:
            continue
        try:
            envelope = _build_prompt_envelope(
                kind=p.get("kind", ""),
                workspace_id=workspace_id,
                session_id=session_id,
                fallback_tool_call_id=tcid,
                metadata=p.get("resume_metadata") or {},
                workspace_name=workspace_name,
                session_label=session_label,
            )
        except Exception:
            # one node's bad metadata must not drop the other nodes' prompts or abort the park; it is not marked
            # sent, so a later re-park may try it again
            logging.getLogger(__name__).exception(
                "channel prompt envelope for session %s node %s (%s) could not be built; skipping it",
                session_id, p.get("node_id"), tcid,
            )
            continue
        if envelope is None:
            continue
        try:
            await dispatcher.dispatch_prompt(envelope=envelope, session=session)
            sent.add(key)
        except Exception:
            logging.getLogger(__name__).exception(
                "_dispatch_to_channels_multi failed for %s/%s",
                session_id, tcid,
            )
    return sent


def _tool_call_id_from_event_key(event_key: str) -> str:
    """Pull the tool_call_id segment out of an event_key."""
    parts = event_key.split(":")
    return parts[-1] if len(parts) >= 3 else ""


__all__ = [
    "ParkedState",
    "PARKED_STATE_SCHEMA_VERSION",
    "ResumePayload",
    "TOOL_WAIT_PARKED_STATE_KIND",
    "ToolWaitParkedState",
    "_dispatch_to_channels",
    "_dispatch_to_channels_multi",
    "_resume_tool_approval",
    "_tool_call_id_from_event_key",
    "classify_marker_payload",
    "classify_resume_payload",
    "make_cancelled_payload",
    "make_timeout_payload",
    "merge_pending_dispatch",
    "reply_payloads_equal",
    "resume_failure_result",
    "resume_call_tool_dispatch",
    "stamp_parked_at",
]
