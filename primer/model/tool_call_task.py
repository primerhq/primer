"""ToolCallTask: scheduling state for one independently claimable tool call.

Every call of a batch is its own claimable unit, so a batch runs in parallel and a gated call does not block its
siblings. The row holds scheduling state only: the ``TOOL_CALL`` / ``TOOL_RESULT`` records in messages.jsonl are the
transcript, and the arguments are never copied here. ``gate`` is the one exception: the parked blob of a job that waits.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import Field

from primer.model.common import Identifiable
from primer.model.principal import PrincipalRef


def tool_call_task_id(session_id: str, scoped_call_id: str) -> str:
    """The row id of a task: ``<session_id>/<scoped_call_id>``.

    A scoped call id (``primer.tap.delta.scoped_tool_call_id``) is unique within ONE session only, and a row id is a
    global primary key and lease key. The qualified form is INTERNAL (row id, lease ``entity_id``, park blobs);
    transcript records and every API field, view, tool and payload keep the scoped id (:func:`external_call_id`).
    Idempotent: an id that already carries this session's qualification is returned unchanged.
    """
    prefix = f"{session_id}/"
    return scoped_call_id if scoped_call_id.startswith(prefix) else f"{prefix}{scoped_call_id}"


def external_call_id(task_id: str, session_id: str) -> str:
    """The scoped call id of ``task_id``: ``task_id`` without its ``<session_id>/`` qualification.

    The ONE place the qualification is stripped. A bare scoped id passes through unchanged (the prefix is matched
    exactly, never guessed from a ``/``, because graph node ids are free-form).
    """
    prefix = f"{session_id}/"
    return task_id[len(prefix):] if task_id.startswith(prefix) else task_id


class MalformedScopedIdError(ValueError):
    """A task id that is not ``[<session_id>/]<node>:tool:<turn_seg>:<seq>``. Handled by each caller, never guessed at."""


@dataclass(frozen=True)
class ScopedId:
    """The parts of a scoped tool-call id. ``turn_seg`` is the turn segment exactly as written in the id."""

    node: str
    turn_no: int
    epoch: int
    seq: int
    scoped: str
    turn_seg: str


# Canonical ASCII integers only: an epoch is written only when it is greater than zero, and a seq is 1-based.
# ``[0-9]``, not ``\d`` (which matches non-ASCII digits), and always with ``fullmatch`` (``$`` accepts a trailing newline).
_TURN_SEG = re.compile(r"(0|[1-9][0-9]*)(\.[1-9][0-9]*)?")
_SEQ = re.compile(r"[1-9][0-9]*")


def parse_scoped_task_id(task_id: str, session_id: str) -> ScopedId:
    """Parse a task id (session-qualified or bare scoped) into its parts. The ONE parser of the scoped-id shape.

    Split from the RIGHT, because graph node ids are free-form and may contain ``:`` or ``.``. The turn segment is
    ``<turn_no>`` or ``<turn_no>.<epoch>`` (accepted, not written today); the seq is 1-based. Both are canonical ASCII
    integers: what only ``int()`` would accept (a sign, whitespace, ``_``, a leading zero) is malformed, as is an empty
    node. ``session_id`` is required: without it a qualified id would yield the node ``<session_id>/<node>`` and no
    error.

    Raises :class:`MalformedScopedIdError` naming the id.
    """
    scoped = external_call_id(task_id, session_id)
    parts = scoped.rsplit(":", 3)
    if len(parts) == 4 and parts[0] and parts[1] == "tool":
        node, _, turn_seg, seq = parts
        turn = _TURN_SEG.fullmatch(turn_seg)
        if turn is not None and _SEQ.fullmatch(seq) is not None:
            epoch = turn.group(2)
            return ScopedId(
                node=node,
                turn_no=int(turn.group(1)),
                epoch=int(epoch[1:]) if epoch else 0,
                seq=int(seq),
                scoped=scoped,
                turn_seg=turn_seg,
            )
    raise MalformedScopedIdError(
        f"malformed scoped tool-call id {task_id!r} (session {session_id!r}): "
        "expected [<session_id>/]<node>:tool:<turn_no>[.<epoch>]:<seq>"
    )


class ToolCallTaskState(StrEnum):
    """Mirrors the design doc's own enum exactly: queued|gated|running|done|failed."""

    QUEUED = "queued"
    GATED = "gated"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class ToolCallTask(Identifiable):
    """One independently-claimable tool call within a session turn.

    ``id`` is the SESSION-QUALIFIED scoped tool-call id
    (``<session_id>/<node>:tool:<turn_seg>:<seq>``, see
    :func:`tool_call_task_id`): the scoped id minted at the SAME dispatch seam
    that creates this row and that mints the durable ``TOOL_CALL`` record
    (unique within ONE session, and what the record carries as its own id),
    with the session in front because a row id is a global primary key and
    every agent session's first call of turn 0 is ``x:tool:0:1``.
    :attr:`scoped_call_id` returns the transcript form, and that is how the
    row and the record are joined. NOT autogenerated (no ``_id_prefix``): the
    dispatch seam always supplies it explicitly.
    """

    session_id: str = Field(..., min_length=1)
    turn_no: int = Field(..., ge=0)
    tool_name: str = Field(..., min_length=1)
    state: ToolCallTaskState = ToolCallTaskState.QUEUED

    # The durable TOOL_CALL record's own seq: a pointer, not a copy. REQUIRED, because it encodes the ordering rule: the
    # record is written first, and only then can the task exist and be claimed. ``read_tool_call_record``
    # (primer.claim.tool_call_lookup) seeks to this seq, checks the record's id against this row's scoped_call_id, and
    # fails loudly on a mismatch instead of scanning for it.
    record_seq: int = Field(..., ge=1)

    # The provider's own id for this call, the only id on the LLM wire: the assistant message in the parked history
    # carries it, so every ToolResultPart handed back to the model (a real result, a poison or orphan synthesis, the
    # coordinator's fallbacks) must carry it too. ``None`` on a row written before this field existed, which the
    # readers treat as "use the scoped id" (the previous behaviour).
    call_id: str | None = None

    # Every id (claimable and notifying) created from the same ToolWaitPark batch, this row's own included; the same
    # list on every row. ToolCallClaimAdapter's terminal branch puts it on a PostReleaseWake; after the release commits,
    # ClaimEngineFactory's hook re-reads every id and wakes the session only when all are DONE or FAILED. The wake key
    # is not stored: it is a pure function of the row's id (primer.session.yields.tool_wait_event_key).
    batch_task_ids: list[str] = Field(default_factory=list)

    # Set while the job waits (state == GATED) and kept until it answers: the
    # blob a classic park stores (primer.session.task_gates.job_gate_blob).
    # The session row lists the gates of its jobs from these rows.
    gate: dict[str, Any] | None = None

    # The replies handed to this job (primer.session.task_gates.forward_task_wakes), one per event key, in the shape
    # of a session's ``resume_event_payloads``. Never removed: a reply handed over twice finds itself here, and the
    # key of a later gate differs because it holds the claim that opened it.
    wakes: dict[str, dict[str, Any]] = Field(default_factory=dict)

    # Set only on a terminal release when the tool call itself failed ("failed" is about the call, not the task). The
    # durable TOOL_RESULT record holds the detail; this is a queryable summary. It is also what the model is shown for a
    # FAILED task that has no result (a poisoned task, or a handler's invalid release, which names the keys it got
    # wrong).
    last_error: str | None = None

    # The tool's result in ToolResultPart's shape, NOT a durable TOOL_RESULT record. The claim worker logs the record of
    # a call it made; primer.worker.tool_wait_resume_coordinator reads this field for the continuation message and logs
    # the record of a call that has none. Written by the park handlers (notifying calls, born DONE) and by the claim
    # executor on a terminal release. Nothing clears it after that read; only ToolCallClaimAdapter.on_release's retry
    # branch resets it.
    result_state: dict[str, Any] | None = None

    # Unclean executions so far: a claim that finds the row RUNNING (the previous holder died) and an explicit failed
    # release count; a clean GATED release, a gate resume and a drain requeue do not. The retry cap reads the LEASE's
    # own counter (``Lease.attempt_count``) instead. Written with ``patch_if`` and the old value in ``where``, so a
    # concurrent increment rejects the write instead of being lost.
    attempts: int = Field(0, ge=0)

    # The per-CLAIM fence for every row write the executor makes. BUILT: ``ToolCallClaimAdapter.
    # on_release`` writes only while the row still carries the releaser's token, so a release
    # that outlived its claim cannot move a row someone else now owns, and ``None`` never
    # matches a fence. BUILT (the same executor): it mints the token
    # (``worker:claimed_at:random``) and writes it with the RUNNING patch, which overwrites the
    # previous holder's token.
    claim_token: str | None = None

    # CONTRACT, not built (nothing stamps it today): the resume coordinator stamps it when it
    # persists this task's TOOL_RESULT record, and retention never prunes a terminal row that
    # has not been materialized.
    materialized_at: datetime | None = None

    #: Ids of the jobs of the same round this one waits for: it may be claimed only when every one is done or failed.
    after: list[str] = Field(default_factory=list)
    #: A read-only call: it may run again when a worker died inside it. Any other call is not repeated.
    repeatable: bool = False
    #: The person of the turn when the round was split; the job runs as that person, whoever answers meanwhile.
    run_as: PrincipalRef | None = None

    created_at: datetime
    #: Written directly before the tool is called, never at claim time: a claim that finds it set on a live row knows a
    #: worker died inside the call.
    started_at: datetime | None = None
    finished_at: datetime | None = None

    @property
    def scoped_call_id(self) -> str:
        """The id this call has in the transcript and on every surface a client acts on (``id`` without the session)."""
        return external_call_id(self.id, self.session_id)

    @property
    def wire_call_id(self) -> str:
        """The id the LLM knows this call by: the provider's raw id, else the scoped id for a legacy row."""
        return self.call_id or self.scoped_call_id


__all__ = [
    "MalformedScopedIdError",
    "ScopedId",
    "ToolCallTask",
    "ToolCallTaskState",
    "external_call_id",
    "parse_scoped_task_id",
    "tool_call_task_id",
]
