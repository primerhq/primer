"""Session message persistence - buffered jsonl appender.

Flushes at 16 KB, when the oldest record is 100 ms old, or on :meth:`flush` / :meth:`aclose`; ticks fire per record. The
writer owns ``seq`` (a caller's ``record.seq`` is overwritten). A batch the workspace never answers BREAKS the writer
after ``_WRITE_TIMEOUT_S``.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Protocol

from pydantic import TypeAdapter

from primer.common.log import redact_credentials
from primer.coordinator.outage import turn_outage, until_reachable
from primer.model.chat import (
    Done,
    Error,
    ExtendedEvent,
    ReasoningDelta,
    StreamEvent,
    TextDelta,
    ToolCallDelta,
    ToolCallEnd,
    ToolCallStart,
    Usage,
    _ClientAction,
    _CompactionNote,
    _ExecutorToolResult,
    _GraphNodeEvent,
    _LlmCall,
    _ModelRetry,
)
from primer.model.except_ import NotFoundError, WorkspaceUnreachableError
from primer.model.principal import PrincipalRef
from primer.model.workspace_session import SessionMessageKind, SessionMessageRecord
from primer.observability import metrics as _metrics
from primer.session import write_clock
from primer.session.mutation_lock import KeyedLock
from primer.tap.delta import (
    KIND_REASONING,
    KIND_TEXT,
    KIND_TOOL,
    part_id,
    scoped_tool_call_id,
)

logger = logging.getLogger(__name__)

# Reusable validator for the discriminated ``StreamEvent`` union.  Used to
# reconstruct the inner StreamEvent carried by a forwarded ``_GraphNodeEvent``
# from its json dump (``inner_payload`` already includes the ``type``
# discriminator - see primer.model.chat._GraphNodeEvent).  Built once at import
# time so per-event reconstruction is cheap.
_STREAM_EVENT_ADAPTER: TypeAdapter[StreamEvent] = TypeAdapter(StreamEvent)

# 16 KB flush threshold
_FLUSH_BYTES = 16 * 1024

# 100 ms flush age threshold (seconds)
_FLUSH_AGE_S = 0.100
#: Seqs a turn's writer leases from the row at a time, and how often it retries a lease the row moved under it.
_SEQ_LEASE_BLOCK = 64
_SEQ_LEASE_ATTEMPTS = 5

#: One order per session among the writers that append while others may (the tool jobs, and the resume writers beside
#: them): a writer takes one seq, has the record in the file, and only then lets go. Its own lock, not the session's
#: lifecycle lock: a slow workspace write must not queue a Stop or a steer behind it.
_APPEND_ORDER = KeyedLock()
#: A job holds it from the look at its row to the append of its result, and a round's resume while it reads which
#: results the log holds: a call ended in between gets one record. Not across worker processes: there the log may show
#: both, the later one counts.
TOOL_RESULT_ORDER = KeyedLock()

# How long a request may stay unanswered from when it is SENT (see ``primer.session.write_clock``) before a flush
# abandons its batch: the workspace is not accepting writes (a dropped connection, which a waiting client never reports;
# a slowly rescheduling deployment raises it). Generous on purpose: an abandoned batch is lost and the writer closed.
# Set from ``AppConfig.session_message_write_timeout_seconds`` (:func:`configure_write_timeout`); read when a flush
# waits.
_WRITE_TIMEOUT_S = 30.0

# How long a batch may wait in all, counting the wait for the messages_lock that the bound above leaves out, in bounds.
# A lock holder that is itself stuck on the dead connection never lets go, and waiting for it without limit would be the
# original hang again.
_QUEUE_CAP_FACTOR = 4

# How often a turn whose write is past its bound looks whether it was stopped.
_LOOK_AGAIN_S = 1.0


def stale_arm_grace_seconds() -> float:
    """How long a wake may hold a turn ``arming`` before the session-messaging sweep judges it dead.

    Above a live wake's documented worst case: it makes at most two message-log flushes while it holds the turn (a
    reopen's invocation divider, then its USER_INPUT), and one flush waits at most ``_WRITE_TIMEOUT_S *
    _QUEUE_CAP_FACTOR`` before the writer gives up; plus a minute for its database calls. Derived from
    ``session_message_write_timeout_seconds``, read when the sweep runs.
    """
    return 2 * _WRITE_TIMEOUT_S * _QUEUE_CAP_FACTOR + 60.0


def configure_write_timeout(seconds: float) -> None:
    """Set the write bound (``AppConfig.session_message_write_timeout_seconds``). Must be a finite number above zero."""
    global _WRITE_TIMEOUT_S  # noqa: PLW0603
    if not (seconds > 0 and math.isfinite(seconds)):
        raise ValueError(f"the message write timeout must be a finite number of seconds above zero, got {seconds!r}")
    _WRITE_TIMEOUT_S = float(seconds)


def write_timeout_seconds() -> float:
    """The write bound in force, for a caller that waits inside a write and must be done before it."""
    return _WRITE_TIMEOUT_S

# Strong references to the appends in flight (see ``WorkspaceMessageWriter._do_flush``): the loop keeps only weak ones
# to its tasks, and an append whose flushing task was cancelled has nobody else holding it.
_APPENDS: set[asyncio.Task[None]] = set()


def _append_done(task: asyncio.Task[None]) -> None:
    _APPENDS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()          # retrieved; the flushing task, if it is still waiting, gets the same exception
    if exc is not None:
        logger.warning("a batch of session message records could not be appended: %r", exc)


class WorkspaceWriteTimeout(TimeoutError, WorkspaceUnreachableError):
    """A batch of records was not accepted within ``_WRITE_TIMEOUT_S``, so the writer is closed and every later append
    and flush raises at once. A ``TimeoutError`` and a ``WorkspaceUnreachableError`` (503). NOTE it is also an
    ``OSError``: a handler that reads an ``OSError`` as "the workspace was removed" must let it through first. A write
    that FAILS raises as itself and leaves the writer open.
    """

    #: The writer stays closed, so a turn does not wait for it (``primer.coordinator.outage.cannot_be_reached``).
    final = True

    def __init__(self, message: str) -> None:
        WorkspaceUnreachableError.__init__(self, message)


class WorkspaceIO(Protocol):
    """Minimal interface the writer uses to persist message lines.

    The concrete implementations live on the workspace runtimes Tests supply a :class:`FakeWorkspaceIO`.
    """

    async def append_message_line(self, session_id: str, line: bytes) -> None:
        """Append a complete jsonl line (with trailing ``\\n``) to the session store."""
        ...

    async def log_holds(self, session_id: str, lines: bytes) -> bool:
        """Whether ``lines`` are near the end of the session's log: a write whose answer was lost may have landed."""
        ...

    async def append_state_line(
        self, workspace_id: str, relative_path: str, line: bytes,
    ) -> None:
        """Append ``line`` to ``relative_path`` in the workspace. Must be safe for concurrent callers writing to
        distinct paths.
        """
        ...


def _masked_failure_record(record: SessionMessageRecord) -> SessionMessageRecord:
    """``record`` with the credentials masked in an error TOOL_RESULT's output.

    The live turn writes its TOOL_RESULT records from a ``ToolResultPart`` (masked when it is built); the resume tails
    write theirs as dicts (``tool_wait_resume_coordinator``, ``session/abandon``), so the writer is where every record
    passes. A successful result is never touched.
    """
    if record.kind != SessionMessageKind.TOOL_RESULT:
        return record
    payload = record.payload
    output = payload.get("output")
    if not payload.get("error") or not isinstance(output, str):
        return record
    masked = redact_credentials(output)
    return record if masked == output else record.model_copy(update={"payload": {**payload, "output": masked}})


class WorkspaceMessageWriter:
    """Buffered jsonl appender for session messages; the first record gets ``start_seq + 1`` (pass the row's
    ``last_seq`` on a session with history).

    ``lease`` (the session storage, for a running turn): the writer moves the row's ``last_seq`` ahead by
    ``_SEQ_LEASE_BLOCK`` and gives the rest back in :meth:`settle`, or records others write repeat its seqs. ``shared``
    (needs ``lease``): for a log other writers append to; it takes one seq at a time and has each record in the file
    before another shared writer of this process takes one. Writers in another process are not covered.
    """

    def __init__(
        self, *, workspace_io: WorkspaceIO, session_id: str, start_seq: int = 0, lease: Any | None = None,
        shared: bool = False,
    ) -> None:
        self._io = workspace_io
        self._session_id = session_id
        self._seq: int = start_seq
        # A turn's writer passes the session storage: it then holds a LEASE on the row's ``last_seq`` (see
        # ``_next_seq``).
        self._lease = lease
        self._leased_to: int = start_seq
        self._shared = shared
        self._lease_block = 1 if shared else _SEQ_LEASE_BLOCK

        # Buffer state
        self._buffer: list[bytes] = []
        self._buffer_size: int = 0
        self._oldest_at: float | None = None  # monotonic clock at first buffered record
        # The append of the batch last taken out of the buffer, while it is still running (see ``_do_flush``).
        self._write: asyncio.Task[None] | None = None
        # When that append was handed over (monotonic clock), what its backend has reported about it (see
        # ``write_clock``), and which seqs it carries, for the bound and for the log line of a loss.
        self._write_started_at: float = 0.0
        self._write_clock: write_clock.WriteClock | None = None
        self._write_span: tuple[int, int] = (0, 0)
        # The seq of the oldest record in the buffer (0 when empty), for the same log line.
        self._buffer_first_seq: int = 0
        # Set when a batch in flight went unanswered past the bound: the writer starts nothing after that (see
        # ``_do_flush``).
        self._broken: str | None = None

    @property
    def last_seq(self) -> int:
        """The highest seq assigned (``start_seq`` before any append). Persist it to the row's ``last_seq`` at turn
        boundaries, so ``(session_id, seq)`` stays monotonic across turns.
        """
        return self._seq

    async def _next_seq(self) -> int:
        """The seq of the next record this writer numbers, leasing a new block from the row when the last one is used
        up.

        The lease is one guarded ``patch_if`` of ``last_seq`` alone, fenced on the value just read, so a writer that
        moved the row first (a steer, an advisory record) is read again and the block starts past its seq: the writer's
        counter jumps over it, which is the only time this writer's seqs are not contiguous. A row that is gone leaves
        the writer on its own counter.
        """
        if self._lease is not None and self._seq >= self._leased_to:
            for _ in range(_SEQ_LEASE_ATTEMPTS):
                row = await self._lease.get(self._session_id)
                if row is None:
                    break
                top = max(row.last_seq, self._seq)
                try:
                    written = await self._lease.patch_if(
                        self._session_id, {"last_seq": top + self._lease_block}, where={"last_seq": [row.last_seq]},
                    )
                except NotFoundError:
                    break
                if written is not None:
                    self._seq, self._leased_to = top, top + self._lease_block
                    break
            else:
                logger.warning("session %s: no seq lease could be taken; numbering from the writer's own counter", self._session_id)
        return self._seq + 1

    async def settle(self) -> None:
        """Give back the part of the lease this writer did not use: the row's ``last_seq`` goes down to the writer's
        last seq.

        Only when nobody took a seq past the lease (the row still holds exactly the lease's end); otherwise the row is
        only ever raised to this writer's last seq, never lowered under a seq another writer took.
        """
        if self._lease is None:
            return
        from primer.session.seq_reservation import advance_last_seq

        if self._leased_to > self._seq:
            try:
                await self._lease.patch_if(
                    self._session_id, {"last_seq": self._seq}, where={"last_seq": [self._leased_to]},
                )
            except NotFoundError:
                return
            self._leased_to = self._seq
        await advance_last_seq(self._lease, self._session_id, self._seq)

    async def reserve_seq(self) -> int:
        """Flush, then hand out the next seq to a record somebody else writes (the executor's compaction marker):
        flushing first keeps the file in seq order, and advancing the counter keeps it unique.
        """
        await self._do_flush()
        self._seq = await self._next_seq()
        return self._seq

    async def append(self, record: SessionMessageRecord) -> int:
        """Append a record (a ``shared`` writer flushes every one) and return the seq the writer assigned it."""
        if not self._shared:
            return await self._buffer_record(record)
        async with _APPEND_ORDER.acquire(self._session_id):
            seq = await self._buffer_record(record)
            await self._do_flush()
        return seq

    async def _buffer_record(self, record: SessionMessageRecord) -> int:
        """Number ``record`` and put it in the buffer; flush when the buffer policy says so."""
        self._raise_if_broken()

        # Assign writer-controlled seq
        self._seq = await self._next_seq()
        assigned_seq = self._seq

        # Rebuild with the correct seq
        record = _masked_failure_record(record).model_copy(update={"seq": assigned_seq})

        # Serialise to jsonl line
        line: bytes = record.model_dump_json().encode() + b"\n"

        # --- tick event fires per-record (before buffering) ---
        # The ``session:{sid}:tick`` bus event is published by the dispatch
        # layer (``primer/session/dispatch.py``) after each append; the
        # WorkspaceTapRouter consumes those ticks to drive the tap.

        # Age policy: the oldest buffered record is too old (decided before this one is added).
        age_due = self._oldest_at is not None and time.monotonic() - self._oldest_at >= _FLUSH_AGE_S

        # Buffer the record BEFORE any flush. It already has its seq, so a cancel that lands in the flush below must not
        # be able to drop it (it used to be flushed around, and a cancel there lost it with the seq already spent).
        self._buffer.append(line)
        self._buffer_size += len(line)
        if self._oldest_at is None:
            self._oldest_at = time.monotonic()
            self._buffer_first_seq = assigned_seq

        if age_due or self._buffer_size >= _FLUSH_BYTES:
            await self._do_flush()

        return assigned_seq

    async def flush(self) -> None:
        """Flush all buffered records to workspace storage."""
        await self._do_flush()

    async def aclose(self) -> None:
        """Flush remaining records and release resources."""
        await self._do_flush()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _do_flush(self) -> None:
        """Write the buffer to ``workspace_io`` and reset it. A batch that left the buffer IS written even if the
        flushing task is cancelled (its append runs as its own task), and a later flush waits for it, so the file stays
        in seq order.

        A batch unanswered for ``_WRITE_TIMEOUT_S`` is ABANDONED, never cancelled or re-sent: the loss is logged, what
        is buffered behind it dropped, the writer BROKEN and :class:`WorkspaceWriteTimeout` raised, so nothing overtakes
        it. A write that FAILS raises as itself and does not break the writer.

        In a turn neither happens while the workspace is only away: the batch waits for it
        (:func:`~primer.coordinator.outage.until_reachable`), and one whose answer was lost is looked for in the log
        before it is sent again. A turn stopped meanwhile loses the batch.
        """
        self._raise_if_broken()
        while self._write is not None and not self._write.done():
            await self._wait_for(self._write)            # waiting does not cancel it, and does not raise its error
        if not self._buffer:
            return
        combined = b"".join(self._buffer)
        self._write_span = (self._buffer_first_seq, self._seq)
        self._buffer = []
        self._buffer_size = 0
        self._oldest_at = None
        self._buffer_first_seq = 0

        async def send() -> None:
            await self._io.append_message_line(self._session_id, combined)

        async def send_unless_landed() -> None:
            if not await self._io.log_holds(self._session_id, combined):
                await send()

        clock = write_clock.WriteClock()
        token = write_clock.bind(clock)          # the append task copies this context, so its backend can report to the clock
        try:
            write = asyncio.ensure_future(until_reachable(send, again=send_unless_landed))
        finally:
            write_clock.unbind(token)
        self._write = write
        self._write_clock = clock
        self._write_started_at = time.monotonic()
        _APPENDS.add(write)
        write.add_done_callback(_append_done)
        await self._wait_for(write)
        write.result()                                   # an append that failed raises here, in the task that awaited it

    async def _wait_for(self, write: asyncio.Task[None]) -> None:
        """Wait for ``write`` until its limit (:meth:`_limit`); abandon it and break the writer if it is not done by
        then.

        Does not cancel ``write`` when the WAITER is cancelled, and does not raise the write's own error (the caller
        reads it). The limit does not hold in a turn that goes on: the write is waiting for the workspace, or for the
        connection to be found dead, which then makes it fail.
        """
        outage = turn_outage.get()
        while not write.done():
            remaining = self._limit() - time.monotonic()
            if remaining <= 0:
                if outage is None or outage.over:
                    self._break_on(write)
                    self._raise_if_broken()
                remaining = _LOOK_AGAIN_S
            await asyncio.wait({write}, timeout=remaining)         # the limit may have moved (the lock was taken): look again

    def _limit(self) -> float:
        """When the batch in flight counts as hung: ``_WRITE_TIMEOUT_S`` after the request was SENT (waiting for
        messages_lock is not a dead workspace), capped at ``_QUEUE_CAP_FACTOR`` bounds after the hand-over so a lock
        holder cannot hold it for ever; a request sent just before the cap still gets a quarter bound. A backend that
        does not report runs from the hand-over.
        """
        start = self._write_started_at
        clock = self._write_clock
        if clock is None or not clock.queued:
            return start + _WRITE_TIMEOUT_S
        cap = start + _WRITE_TIMEOUT_S * _QUEUE_CAP_FACTOR
        if clock.sent_at is None:
            return cap
        return max(min(clock.sent_at + _WRITE_TIMEOUT_S, cap), clock.sent_at + _WRITE_TIMEOUT_S / 4)

    def _break_on(self, write: asyncio.Task[None]) -> None:
        """Abandon the unanswered ``write``: log the loss once, drop the buffer, close the writer."""
        if self._broken is not None:
            return                                       # another waiter gave up on it first
        _metrics.message_write_abandoned_total.inc()
        first, last = self._write_span
        dropped = len(self._buffer)
        self._broken = (
            f"the workspace did not accept a batch of message records (seq {first}-{last}) within {_WRITE_TIMEOUT_S:g}s; "
            "the writer is closed"
        )
        logger.warning(
            "session %s: %s; that batch is abandoned (it is never re-sent; if the workspace answers late it lands once) and %d "
            "buffered record(s) behind it are dropped",
            self._session_id, self._broken, dropped,
        )
        self._buffer = []
        self._buffer_size = 0
        self._oldest_at = None
        self._buffer_first_seq = 0
        write.add_done_callback(self._abandoned_write_done)

    def _abandoned_write_done(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is None:
            logger.warning(
                "session %s: the abandoned batch of message records (seq %d-%d) was accepted by the workspace after all; it is in the "
                "log once, after any records a later turn wrote",
                self._session_id, *self._write_span,
            )

    def _raise_if_broken(self) -> None:
        if self._broken is not None:
            raise WorkspaceWriteTimeout(f"session {self._session_id}: {self._broken}")


async def publish_tick(event_bus: Any, session_id: str, seq: int) -> None:
    """Tell the tap the session's log now goes to ``seq``. Advisory: a publish that fails is logged and swallowed.

    The record is already appended (or durable); a console catches up on its next read. A turn must not fail, strand its
    row or skip writing ``last_seq`` back because a NOTIFY failed, as ``_publish_terminal`` already treats its own
    publish.
    """
    if event_bus is None:
        return
    try:
        await event_bus.publish(f"session:{session_id}:tick", {"seq": seq})
    except Exception:  # noqa: BLE001 - advisory
        logger.warning("session %s: the tick for seq %d could not be published", session_id, seq, exc_info=True)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class _LastAssistantToken:
    """Fingerprint and provenance of the last durable assistant-token record."""

    turn_no: int
    text: str
    source: Literal["ordinary", "graph_end_nested", "graph_end_top_level"]


@dataclass(frozen=True)
class _SuppressedGraphEnd:
    """A pass-through End kept until the stream proves it has a sibling End."""

    turn_no: int
    record: SessionMessageRecord
    nested: bool


@dataclass
class _CoalesceState:
    """The buffered deltas of a turn, coalesced into one record on Done/ToolCallEnd, plus the latest Usage for the DONE
    envelope. Keyed by ``node_id`` (None = agent-only), as concurrent fan-out nodes share one stream; a sibling's
    ``graph_transition`` can interleave seq-wise with buffered text (cosmetic).
    """

    text_buffers: dict[str | None, str] = field(default_factory=dict)
    # Model reasoning / extended thinking, coalesced exactly like the
    # answer text. Flushed as a REASONING record BEFORE the buffered
    # answer at every flush point, so the transcript orders thought ->
    # action the way the model produced them. Until 2026-08-25 the
    # adapters' ReasoningDelta events were silently dropped here and
    # thinking never reached the transcript at all.
    reasoning_buffers: dict[str | None, str] = field(default_factory=dict)
    last_usage_by: dict[str | None, Usage] = field(default_factory=dict)
    # The name from ToolCallStart, for the paired ToolCallEnd (same id, no name), keyed by (node_id, call id): adapters
    # number ids per stream, so concurrent fan-out siblings can share one. Popped on ToolCallEnd; an unmatched start
    # stays for this state's lifetime.
    tool_names: dict[tuple[str | None, str], str] = field(default_factory=dict)
    # Per-node monotonic counter, incremented once per ToolCallStart, feeding the scoped tool-call id below. node_id
    # alone disambiguates SIBLINGS sharing a raw id within the same tool-round, but not two DIFFERENT tool-rounds on the
    # SAME node (each adapter's id counter resets every stream call) - the seq closes that gap too.
    tool_call_seq: dict[str | None, int] = field(default_factory=dict)
    # Raw provider id -> scoped id ("<node>:tool:<turn_no>:<seq>"): more than one tool call can happen per node per
    # turn. Minted at ToolCallStart (before ToolCallDelta needs it), read (not popped) through ToolCallEnd, and popped
    # at the matching _ExecutorToolResult - the one guaranteed-last consumer, since loop.py's tool-rounds are strictly
    # sequential. Keyed by (node_id, raw_id) like tool_names above.
    scoped_call_ids: dict[tuple[str | None, str], str] = field(default_factory=dict)
    # Scoped call id -> the TOOL_CALL record's own seq, filled by the dispatch loop right after append() returns
    # (translate_stream_event is synchronous and never sees it). Safe because this surface is a pull-based generator
    # chain with no fan-out queue between. Never popped; lasts one turn.
    tool_call_record_seq: dict[str, int] = field(default_factory=dict)
    # Scoped id -> the TOOL_CALL record's tool name, for the ``ToolCallTask`` rows of a ToolWaitPark (which carries only
    # ids). NO ENTRY, never a placeholder, when the name is missing: the ``tool_name is None`` check must see a miss, or
    # an unexecutable row is made.
    tool_call_record_name: dict[str, str] = field(default_factory=dict)
    # Fingerprint and provenance of the most recent ASSISTANT_TOKEN record actually written to the log, whichever node
    # produced it. A global tracker, not per-node: "the preceding ASSISTANT_TOKEN" is a messages.jsonl-order concept,
    # not a graph-topology one. A graph's End node suppresses a byte-identical pass-through only when this names an
    # ordinary token. Keep provenance in the same immutable value as text and turn number so no assignment can leave it
    # stale.
    last_assistant_token: _LastAssistantToken | None = None
    # A byte-identical End is omitted while it is the run's only top-level result: the preceding ordinary token already
    # carries the same answer. Keep the complete suppressed record, though. If another top-level End arrives in the same
    # turn, the first one is an independent result and must be emitted immediately before its sibling. A suppressed
    # nested End is tracked too; nested results are never promoted into the parent's result set.
    suppressed_graph_end: _SuppressedGraphEnd | None = None
    # The turn whose stream has actually emitted a TOP-LEVEL End record.
    # Ordinary text may be written later by an interleaved graph node and
    # replace ``last_assistant_token``; it must not make a later top-level End
    # look like the run's sole pass-through result. Nested Ends never set this.
    top_level_graph_end_emitted_turn_no: int | None = None
    # Multi-round text/reasoning part ids (see _round_part_id): how many times
    # this node's text/reasoning buffers have already been flushed into a
    # durable record. 0 keeps the legacy, round-less part_id, so the first
    # round of every turn is byte-identical to before; every later round gets
    # the id with its 1-based round number appended.
    part_rounds: dict[str | None, int] = field(default_factory=dict)


class _DeltaSink(Protocol):
    """Duck-typed ephemeral-delta sink (``primer.tap.delta.DeltaBuffer``). The translator is synchronous, so it only
    drives :meth:`on_delta` and :meth:`close`; None skips the live path.
    """

    def on_delta(self, pid: str, kind: str, delta: str) -> None: ...

    def close(self, pid: str) -> None: ...


def _round_part_id(
    state: _CoalesceState, node_id: str | None, kind: str, turn_no: int,
) -> str:
    """The part_id of this node's CURRENT text/reasoning round: the frontend finalizes a part at its durable record, so
    each later round gets the round number appended (round 1 keeps the bare id), or its deltas are dropped.
    """
    base = part_id(node_id, kind, turn_no)
    round_no = state.part_rounds.get(node_id, 0)
    return base if round_no == 0 else f"{base}:{round_no + 1}"


def _advance_part_round(state: _CoalesceState, node_id: str | None) -> None:
    """A flush point passed: the node's next text/reasoning round gets the next part_id."""
    state.part_rounds[node_id] = state.part_rounds.get(node_id, 0) + 1


def translate_stream_event(
    event: StreamEvent,
    state: _CoalesceState,
    node_id: str | None = None,
    delta_sink: "_DeltaSink | None" = None,
    turn_no: int = 0,
) -> "SessionMessageRecord | list[SessionMessageRecord] | None":
    """Translate one stream event into records (chat-selective cadence): deltas and Usage only accumulate; ToolCallEnd
    and Done flush the buffers. ``node_id`` attributes the records to a graph node, and a ``_GraphNodeEvent`` is
    unwrapped and recursed with its own. The worker writes USER_INPUT, CANCELLED, YIELDED and RESUMED. ``turn_no`` goes
    into ``part_id()`` so ids never repeat across turns.
    """
    now = _now_utc()

    # Graph runtime terminal-failure event and End-node output event. Imported locally to avoid a hard import-time
    # dependency from primer.session on primer.graph (the latter brings in jinja2 + jsonschema, which the agent-only
    # session path doesn't need).
    from primer.graph.base import (
        _GraphEndOutputEvent,
        _GraphErrorEvent,
        _GraphTransitionEvent,
    )

    # A graph node's event, wrapped with its node_id: rebuild the inner StreamEvent and recurse, so it is persisted as
    # on the agent path. A node's tool result arrives doubly wrapped and lands on the TOOL_RESULT branch.
    if isinstance(event, ExtendedEvent) and isinstance(event.extended, _GraphNodeEvent):
        try:
            inner = _STREAM_EVENT_ADAPTER.validate_python(event.extended.inner_payload)
        except Exception:
            # Inner event isn't a reconstructable StreamEvent - drop, exactly
            # as an unhandled event would be dropped on the agent path.
            return None
        return translate_stream_event(
            inner, state, node_id=event.extended.node_id, delta_sink=delta_sink,
            turn_no=turn_no,
        )

    if isinstance(event, _GraphTransitionEvent):
        # Graph-runtime node-lifecycle transition. Maps 1:1 to a graph_transition record whose payload stays small;
        # record_to_tap_event turns it into a TapEventClass.GRAPH_TRANSITION event for the tap.
        #
        # This record is emitted immediately and never buffers, so its seq may land between a *concurrent* sibling
        # node's buffered TextDeltas and that sibling's flush. Accepted as cosmetic - seqs stay monotonic and nothing is
        # lost.
        return SessionMessageRecord(
            seq=1,  # WorkspaceMessageWriter overwrites
            kind=SessionMessageKind.GRAPH_TRANSITION,
            payload={
                "node_id": event.node_id,
                "node_kind": event.node_kind,
                "phase": event.phase,
                "status": event.status,
            },
            node_id=event.node_id,
            created_at=now,
        )

    if isinstance(event, _GraphErrorEvent):
        graph_error_record = SessionMessageRecord(
            seq=1,  # WorkspaceMessageWriter overwrites
            kind=SessionMessageKind.ERROR,
            payload={
                "code": event.code,
                "message": redact_credentials(event.message),
                "node_id": event.node_id,
                "path": event.path,
            },
            node_id=event.node_id,
            created_at=now,
        )
        return _after_the_partial_output(graph_error_record, state, delta_sink, turn_no)

    if isinstance(event, _GraphEndOutputEvent):
        # An End node with no/empty output_template renders "" - writing that as an ASSISTANT_TOKEN is pure noise in
        # every graph transcript, so skip it outright rather than persist an empty answer bubble.
        if not event.text:
            return None
        end_payload: dict[str, Any] = {
            "text": event.text,
            "parsed": event.parsed,
            "end_node_id": event.end_node_id,
        }
        if event.nested:
            # A subgraph's End output forwarded by its parent: kept in the transcript, but not the run's result.
            end_payload["nested"] = True
        record = SessionMessageRecord(
            seq=1,  # WorkspaceMessageWriter overwrites
            kind=SessionMessageKind.ASSISTANT_TOKEN,
            payload=end_payload,
            node_id=event.end_node_id,
            created_at=now,
        )
        suppressed = state.suppressed_graph_end
        if suppressed is not None and suppressed.turn_no != turn_no:
            # A coalesce state normally lives for one turn, but tests and
            # defensive callers may reuse one. Never recover an old turn's
            # deferred End into a later turn.
            state.suppressed_graph_end = None
            suppressed = None
        if (
            state.top_level_graph_end_emitted_turn_no is not None
            and state.top_level_graph_end_emitted_turn_no != turn_no
        ):
            state.top_level_graph_end_emitted_turn_no = None
        top_level_end_emitted = state.top_level_graph_end_emitted_turn_no == turn_no
        # A passthrough End renders the same text as an ordinary ASSISTANT_TOKEN of this turn, so a second record adds
        # nothing. A graph-End record differs: a nested End cannot stand for the parent's result when another top-level
        # End exists, and several top-level Ends are independent results. Compare final COALESCED text, never raw deltas
        # (a whitespace-only change writes both: accepted).
        previous = state.last_assistant_token
        ordinary_duplicate = (
            previous is not None
            and previous.turn_no == turn_no
            and previous.text == event.text
            and previous.source == "ordinary"
        )
        if event.nested:
            if ordinary_duplicate:
                # A later parent End with the same text may itself need to
                # be recovered if another top-level End follows. Remember
                # this semantic event without claiming it was durable.
                if suppressed is None or suppressed.nested:
                    state.suppressed_graph_end = _SuppressedGraphEnd(
                        turn_no=turn_no, record=record, nested=True,
                    )
                return None
            if suppressed is not None and suppressed.nested:
                state.suppressed_graph_end = None
            state.last_assistant_token = _LastAssistantToken(
                turn_no=turn_no,
                text=event.text,
                source="graph_end_nested",
            )
            return record

        if suppressed is not None and not suppressed.nested:
            # This is a second independent top-level End. The earlier
            # pass-through was only redundant while it was the sole result;
            # emit it first so the writer preserves graph result order.
            state.suppressed_graph_end = None
            state.top_level_graph_end_emitted_turn_no = turn_no
            state.last_assistant_token = _LastAssistantToken(
                turn_no=turn_no,
                text=event.text,
                source="graph_end_top_level",
            )
            return [suppressed.record, record]

        if suppressed is not None and suppressed.nested:
            # The parent's End supersedes a suppressed child result. If this
            # parent is itself a pass-through, defer the parent record below.
            state.suppressed_graph_end = None
        if ordinary_duplicate and not top_level_end_emitted:
            state.suppressed_graph_end = _SuppressedGraphEnd(
                turn_no=turn_no, record=record, nested=False,
            )
            return None
        state.top_level_graph_end_emitted_turn_no = turn_no
        state.last_assistant_token = _LastAssistantToken(
            turn_no=turn_no,
            text=event.text,
            source="graph_end_top_level",
        )
        return record

    if isinstance(event, Usage):
        # Accumulate so the DONE record can carry a usage envelope.  Providers
        # that emit cumulative counts (Anthropic, Google) overwrite on every
        # chunk; terminal-only providers (OpenAI, Ollama) set it once.  Keyed
        # by node_id so concurrent fan-out siblings don't clobber each other's
        # token counts (None = agent-only path).
        state.last_usage_by[node_id] = event
        return None

    if isinstance(event, TextDelta):
        # Keyed by node_id so interleaved sibling-node text never mixes.
        state.text_buffers[node_id] = state.text_buffers.get(node_id, "") + event.text
        if delta_sink is not None:
            delta_sink.on_delta(
                _round_part_id(state, node_id, KIND_TEXT, turn_no), KIND_TEXT, event.text,
            )
        return None

    if isinstance(event, ReasoningDelta):
        # Same coalescing discipline as TextDelta; flushed as a
        # REASONING record at the same flush points.
        state.reasoning_buffers[node_id] = (
            state.reasoning_buffers.get(node_id, "") + event.text
        )
        if delta_sink is not None:
            delta_sink.on_delta(
                _round_part_id(state, node_id, KIND_REASONING, turn_no), KIND_REASONING, event.text,
            )
        return None

    if isinstance(event, ToolCallStart):
        # ToolCallStart carries the tool name; the paired ToolCallEnd (same
        # id) does not. Stash it so the TOOL_CALL record below can persist the
        # real name. Produces no record itself (the call is persisted on End).
        # Keyed by (node_id, id): synthesized ids can collide across
        # concurrent fan-out siblings, so node_id disambiguates.
        state.tool_names[(node_id, event.id)] = event.name
        # mint the scoped id NOW (not at End) - ToolCallDelta, which arrives between Start and End, needs the same id
        # the durable TOOL_CALL record will carry, for live-arguments reconciliation to work. See
        # _CoalesceState.scoped_call_ids.
        seq = state.tool_call_seq.get(node_id, 0) + 1
        state.tool_call_seq[node_id] = seq
        state.scoped_call_ids[(node_id, event.id)] = scoped_tool_call_id(
            node_id, turn_no, seq
        )
        return None

    if isinstance(event, ToolCallDelta):
        # Like TextDelta this coalesces into the single TOOL_CALL record (produced on ToolCallEnd), so it produces no
        # durable record of its own - but it feeds the delta sink so a client can render the arguments as they stream.
        # The part_id is the SCOPED tool-call id, because the paired TOOL_CALL record carries the same scoped id and the
        # client reconciles the live arguments to it by that id. Falls back to the raw id if ToolCallStart's mint is
        # missing (defensive).
        if delta_sink is not None:
            scoped_id = state.scoped_call_ids.get((node_id, event.id), event.id)
            delta_sink.on_delta(scoped_id, KIND_TOOL, event.arguments_delta)
        return None

    if isinstance(event, ToolCallEnd):
        records: list[SessionMessageRecord] = []
        thought = state.reasoning_buffers.get(node_id, "")
        if thought:
            records.append(
                SessionMessageRecord(
                    seq=1,
                    kind=SessionMessageKind.REASONING,
                    payload={
                        "text": thought,
                        "part_id": _round_part_id(state, node_id, KIND_REASONING, turn_no),
                    },
                    node_id=node_id,
                    created_at=now,
                )
            )
            state.reasoning_buffers[node_id] = ""
        buffered = state.text_buffers.get(node_id, "")
        if buffered:
            records.append(
                SessionMessageRecord(
                    seq=1,
                    kind=SessionMessageKind.ASSISTANT_TOKEN,
                    payload={
                        "text": buffered,
                        "part_id": _round_part_id(state, node_id, KIND_TEXT, turn_no),
                    },
                    node_id=node_id,
                    created_at=now,
                )
            )
            state.text_buffers[node_id] = ""
            state.last_assistant_token = _LastAssistantToken(
                turn_no=turn_no,
                text=buffered,
                source="ordinary",
            )
        # The durable TOOL_CALL id is the SCOPED id minted at ToolCallStart (the raw provider id restarts at the same
        # value every llm.stream() call and can collide across tool-rounds and concurrent fan-out siblings - see
        # _CoalesceState.scoped_call_ids). Read, not popped: the LATER _ExecutorToolResult event for this same call
        # still needs to resolve back to it.
        scoped_id = state.scoped_call_ids.get((node_id, event.id), event.id)
        records.append(
            SessionMessageRecord(
                seq=1,
                kind=SessionMessageKind.TOOL_CALL,
                payload={
                    "id": scoped_id,
                    "name": state.tool_names.pop((node_id, event.id), None),
                    "arguments": event.arguments,
                    # The raw provider id, preserved alongside the scoped "id" above. primer.session.delegation's
                    # DelegationRecorder stamps a delegated record's payload["delegate_tool_call_id"] with the raw id
                    # (it never sees this _CoalesceState's scoped-id minting), so primer.session.timeline's
                    # delegation-nesting lookup needs the raw id to find its parent. Every OTHER consumer keys off
                    # "id"/"call_id" (the scoped id) as usual.
                    "raw_id": event.id,
                },
                node_id=node_id,
                created_at=now,
            )
        )
        # The text/reasoning parts end here; the tool-input part ends here too
        # (its part_id is the SCOPED tool call id, matching what ToolCallDelta
        # opened it under above). A part with no deltas is a no-op.
        if delta_sink is not None:
            delta_sink.close(_round_part_id(state, node_id, KIND_TEXT, turn_no))
            delta_sink.close(_round_part_id(state, node_id, KIND_REASONING, turn_no))
            delta_sink.close(scoped_id)
        # The round's buffers became records: the node's NEXT round (the
        # model is called again after the tools run) streams into a fresh
        # part_id, not this round's already-finalized one.
        _advance_part_round(state, node_id)
        if len(records) == 1:
            return records[0]
        return records

    if isinstance(event, ExtendedEvent) and isinstance(event.extended, _CompactionNote):
        note = event.extended
        return SessionMessageRecord(
            seq=1,  # WorkspaceMessageWriter overwrites
            kind=SessionMessageKind.COMPACTION_NOTE,
            payload={
                "outcome": note.outcome,
                "reason": note.reason,
                "estimated_tokens": note.estimated_tokens,
                "trigger_tokens": note.trigger_tokens,
            },
            node_id=node_id,
            created_at=now,
        )

    if isinstance(event, ExtendedEvent) and isinstance(event.extended, _LlmCall):
        call = event.extended
        return SessionMessageRecord(
            seq=1,  # WorkspaceMessageWriter overwrites
            kind=SessionMessageKind.LLM_CALL,
            payload={
                "profile_id": call.profile_id,
                "provider_id": call.provider_id,
                "model": call.model,
                "input_tokens": call.input_tokens,
                "output_tokens": call.output_tokens,
                **(
                    {"estimated_input_tokens": call.estimated_input_tokens}
                    if call.estimated_input_tokens is not None else {}
                ),
                **(
                    {"cached_input_tokens": call.cached_input_tokens}
                    if call.cached_input_tokens is not None else {}
                ),
                **({"context_length": call.context_length} if call.context_length is not None else {}),
                **({"guard": call.guard} if call.guard != "none" else {}),
                **({"no_done": True} if call.no_done else {}),
                "duration_ms": call.duration_ms,
                "status": call.status,
            },
            node_id=node_id,
            created_at=now,
        )

    if isinstance(event, ExtendedEvent) and isinstance(
        event.extended, _ExecutorToolResult
    ):
        # Resolve back to the SAME scoped id the paired TOOL_CALL record carries - this is the LAST consumer of the
        # mapping entry, so pop it (loop.py's tool-rounds are strictly sequential: every round's results land before the
        # next round's ToolCallStart could reuse the same raw id). Falls back to the raw id if the mapping is somehow
        # missing (defensive).
        scoped_call_id = state.scoped_call_ids.pop(
            (node_id, event.extended.call_id), event.extended.call_id,
        )
        return SessionMessageRecord(
            seq=1,
            kind=SessionMessageKind.TOOL_RESULT,
            payload={
                "call_id": scoped_call_id,
                # A failure's text is whatever the tool's exception printed (httpx prints the request URL whole,
                # credentials included) or a child agent's or graph's failure body; the file is served whole by GET
                # /sessions/{sid}/messages. A successful result is data and is stored as it is.
                "output": (
                    redact_credentials(event.extended.output)
                    if event.extended.error and isinstance(event.extended.output, str) else event.extended.output
                ),
                "error": event.extended.error,
                # A workspace tool's own extra data (grep's match_count/file_count, ...) is the last of three drop
                # points on this path (ToolResultPart -> _ExecutorToolResult -> here). Additive and defensive: a record
                # persisted before this field existed simply has no "metadata" key, and every reader of this payload
                # already treats it as optional.
                "metadata": event.extended.metadata,
            },
            node_id=node_id,
            created_at=now,
        )

    if isinstance(event, ExtendedEvent) and isinstance(
        event.extended, _ClientAction
    ):
        # Resolve to the SAME scoped id the paired TOOL_CALL record carries - a client-delivered tool's streaming
        # ToolCallEnd has already run by the time _dispatch_tool_calls builds this event, so the mapping is already
        # populated. Read, not popped: the notifying contract still emits a TOOL_RESULT after this delivery frame, which
        # is the actual last consumer.
        return SessionMessageRecord(
            seq=1,
            kind=SessionMessageKind.CLIENT_ACTION,
            payload={
                "call_id": state.scoped_call_ids.get(
                    (node_id, event.extended.call_id), event.extended.call_id,
                ),
                "name": event.extended.name,
                "arguments": dict(event.extended.arguments or {}),
            },
            node_id=node_id,
            created_at=now,
        )

    if isinstance(event, Done):
        records = []
        thought = state.reasoning_buffers.get(node_id, "")
        if thought:
            records.append(
                SessionMessageRecord(
                    seq=1,
                    kind=SessionMessageKind.REASONING,
                    payload={
                        "text": thought,
                        "part_id": _round_part_id(state, node_id, KIND_REASONING, turn_no),
                    },
                    node_id=node_id,
                    created_at=now,
                )
            )
            state.reasoning_buffers[node_id] = ""
        buffered = state.text_buffers.get(node_id, "")
        if buffered:
            records.append(
                SessionMessageRecord(
                    seq=1,
                    kind=SessionMessageKind.ASSISTANT_TOKEN,
                    payload={
                        "text": buffered,
                        "part_id": _round_part_id(state, node_id, KIND_TEXT, turn_no),
                    },
                    node_id=node_id,
                    created_at=now,
                )
            )
            state.text_buffers[node_id] = ""
            state.last_assistant_token = _LastAssistantToken(
                turn_no=turn_no,
                text=buffered,
                source="ordinary",
            )
        done_payload: dict = {"stop_reason": event.stop_reason, "raw_reason": event.raw_reason}
        last_usage = state.last_usage_by.get(node_id)
        if last_usage is not None:
            u = last_usage
            usage_dict: dict = {
                "input_tokens": u.input_tokens,
                "output_tokens": u.output_tokens,
            }
            if u.cached_input_tokens is not None:
                usage_dict["cached_input_tokens"] = u.cached_input_tokens
            if u.reasoning_tokens is not None:
                usage_dict["reasoning_tokens"] = u.reasoning_tokens
            done_payload["usage"] = usage_dict
        done_record = SessionMessageRecord(
            seq=1,
            kind=SessionMessageKind.DONE,
            payload=done_payload,
            node_id=node_id,
            created_at=now,
        )
        # Done is terminal for this (node) stream within the coalesce state:
        # drop its per-node buffers so a stray second Done can't replay a
        # stale usage envelope (mirrors the text-buffer clear discipline) and
        # the dicts don't accumulate dead keys across many nodes.
        state.text_buffers.pop(node_id, None)
        state.reasoning_buffers.pop(node_id, None)
        state.last_usage_by.pop(node_id, None)
        if delta_sink is not None:
            delta_sink.close(_round_part_id(state, node_id, KIND_TEXT, turn_no))
            delta_sink.close(_round_part_id(state, node_id, KIND_REASONING, turn_no))
        _advance_part_round(state, node_id)
        if records:
            records.append(done_record)
            return records
        return done_record

    if isinstance(event, Error):
        error_record = SessionMessageRecord(
            seq=1,
            kind=SessionMessageKind.ERROR,
            # The record is served whole by ``/messages``: a URL credential or a query key in the provider's words must
            # not be persisted (dispatch's own ERROR record and the turn log redact theirs the same way).
            payload={"message": redact_credentials(event.message), "code": event.code, "fatal": event.fatal},
            node_id=node_id,
            created_at=now,
        )
        if not event.fatal:
            return error_record
        # A failure scoped to a node (a graph fan-out names it) ends THAT node's stream only: a healthy parallel sibling
        # keeps its buffers and its live part, and flushes them at its own Done or tool call. Unscoped (the agent-only
        # path, or the run itself failing) it ends every stream.
        return _after_the_partial_output(error_record, state, delta_sink, turn_no, node_id=node_id if node_id is not None else _EVERY_NODE)

    # All other events (StreamStart, ToolCallDelta, MediaDelta,
    # ExtendedEvent without _ExecutorToolResult / _GraphNodeEvent) - silently
    # dropped. (ToolCallStart is handled above: it records the tool name.)
    return None


# "Every node" for ``flush_partial_output``: ``None`` is a real node id (the agent-only path), so "no filter" needs its
# own marker.
_EVERY_NODE: Any = object()


def _after_the_partial_output(
    record: "SessionMessageRecord",
    state: "_CoalesceState",
    delta_sink: "_DeltaSink | None",
    turn_no: int,
    node_id: "str | None | object" = _EVERY_NODE,
) -> "SessionMessageRecord | list[SessionMessageRecord]":
    """``record`` preceded by whatever the turn had streamed and not yet written: a terminal ERROR reaches no flush
    point, and the text must land BEFORE it, or it vanishes on refresh. ``node_id`` limits it to one node's buffers.
    """
    partial = flush_partial_output(state, delta_sink=delta_sink, turn_no=turn_no, node_id=node_id)
    return [*partial, record] if partial else record


def flush_partial_output(
    state: "_CoalesceState",
    *,
    delta_sink: "_DeltaSink | None" = None,
    turn_no: int = 0,
    node_id: "str | None | object" = _EVERY_NODE,
) -> list[SessionMessageRecord]:
    """Drain the coalesce buffers into records when a turn is cut short (Stop, Cancel, failure), thought before answer,
    and close the live parts; append the CANCELLED or ERROR record after them. ``node_id`` limits it to one node's (a
    healthy sibling keeps its buffers). ``last_assistant_token`` is deliberately NOT set: a stopped turn has no final
    result.
    """
    now = _now_utc()
    records: list[SessionMessageRecord] = []
    if node_id is _EVERY_NODE:
        node_ids = list(dict.fromkeys([*state.reasoning_buffers, *state.text_buffers]))
    else:
        node_ids = [node_id] if node_id in state.reasoning_buffers or node_id in state.text_buffers else []
    for node_id in node_ids:
        thought = state.reasoning_buffers.pop(node_id, "")
        if thought:
            records.append(
                SessionMessageRecord(
                    seq=1,
                    kind=SessionMessageKind.REASONING,
                    payload={
                        "text": thought,
                        "part_id": _round_part_id(state, node_id, KIND_REASONING, turn_no),
                    },
                    node_id=node_id,
                    created_at=now,
                )
            )
        buffered = state.text_buffers.pop(node_id, "")
        if buffered:
            records.append(
                SessionMessageRecord(
                    seq=1,
                    kind=SessionMessageKind.ASSISTANT_TOKEN,
                    payload={
                        "text": buffered,
                        "part_id": _round_part_id(state, node_id, KIND_TEXT, turn_no),
                    },
                    node_id=node_id,
                    created_at=now,
                )
            )
        if delta_sink is not None:
            delta_sink.close(_round_part_id(state, node_id, KIND_TEXT, turn_no))
            delta_sink.close(_round_part_id(state, node_id, KIND_REASONING, turn_no))
        _advance_part_round(state, node_id)
    return records


async def stash_and_flush_tool_call_record(
    rec: SessionMessageRecord,
    seq: int,
    *,
    coalesce_state: "_CoalesceState",
    writer: WorkspaceMessageWriter,
    tool_calls_as_claims_enabled: bool,
) -> None:
    """Shared by the live turn loop and the graph resume drain; a no-op unless ``rec`` is a TOOL_CALL and
    ``tool_calls_as_claims_enabled``. Stashes its seq and name (NO entry for a missing name) for the ``ToolWaitPark``
    row creation, then flushes at once: a worker in ANOTHER PROCESS reads ``messages.jsonl``, so durable means flushed.
    """
    if rec.kind != SessionMessageKind.TOOL_CALL or not tool_calls_as_claims_enabled:
        return
    coalesce_state.tool_call_record_seq[rec.payload["id"]] = seq
    tool_call_name = rec.payload.get("name")
    if tool_call_name is not None:
        coalesce_state.tool_call_record_name[rec.payload["id"]] = tool_call_name
    await writer.flush()


def stash_graph_scoped_ids(
    graph_checkpoint: dict[str, Any] | None, coalesce_state: "_CoalesceState",
) -> dict[str, int]:
    """Stamp ``scoped_tool_call_id`` (and ``remaining_scoped_call_ids`` for an unfinished round) into a graph
    checkpoint's pending entries IN PLACE, while the ``_CoalesceState`` that minted them is in scope; an entry that
    already has one keeps it. Returns the per-node mint counters for ``ParkedState.node_tool_call_seq`` ({} for an agent
    park).
    """
    if graph_checkpoint is None:
        return {}
    for entries_key in ("pending_toolcalls", "pending_agent_yields"):
        for entry in graph_checkpoint.get(entries_key) or []:
            if entries_key == "pending_agent_yields" and entry.get("remaining_calls") and not entry.get("remaining_scoped_call_ids"):
                entry["remaining_scoped_call_ids"] = {
                    call["id"]: scoped
                    for call in entry["remaining_calls"]
                    if (scoped := coalesce_state.scoped_call_ids.get((entry.get("node_id"), call.get("id")))) is not None
                }
            if entry.get("scoped_tool_call_id") is not None:
                continue
            sid = coalesce_state.scoped_call_ids.get(
                (entry.get("node_id"), entry.get("row_call_id") or entry.get("tool_call_id"))
            )
            if sid is not None:
                entry["scoped_tool_call_id"] = sid
    return dict(coalesce_state.tool_call_seq)


class TurnInvariantError(RuntimeError):
    """A deterministic bookkeeping invariant of the turn broke (another session's row holds the id, a parked call has no
    durable TOOL_CALL record, or a different record_seq): the park arms end the session failed. NOT for transient
    storage errors. A ``RuntimeError``.
    """


async def _create_tool_call_task_idempotent(
    task_storage, task: "Any", *, session_id: str, strict: bool = True,
) -> None:
    """Create ``task``, tolerating a crash-and-retry replay of the SAME scoped id.

    A crash after the rows are created but before ``on_release`` applies the park re-runs the turn, which mints
    identical ids and record_seq (``last_seq`` never advanced), so a ``ConflictError`` whose row has this record_seq is
    a replay and a no-op; a different record_seq raises. A re-run that emits a DIFFERENT batch orphans the old rows (the
    liveness check in ``tool_wait_resume_coordinator``). ``strict=False`` (the graph-resume repark, where ``last_seq``
    advanced before the drain and the retry's record_seq differs) treats ANY existing row as a replay, as comparing
    would end the session failed.
    """
    from primer.model.except_ import ConflictError

    try:
        await task_storage.create(task)
    except ConflictError:
        existing = await task_storage.get(task.id)
        if existing is not None and existing.session_id != task.session_id:
            # Row ids are session-qualified (S1b), so this should be unreachable; if a row of ANOTHER session holds
            # this id, adopting it would hand this session that session's result. Never a replay, whatever the seq.
            raise TurnInvariantError(
                f"session {session_id} ToolCallTask {task.id!r} already exists for session "
                f"{existing.session_id!r}: a cross-session id collision, not a crash-retry replay"
            ) from None
        if existing is not None and existing.record_seq == task.record_seq:
            logger.info(
                "session %s ToolCallTask %r already exists with matching "
                "record_seq %d - crash-and-retry replay, treating as a "
                "no-op",
                session_id, task.id, task.record_seq,
            )
            return
        if not strict and existing is not None:
            logger.debug(
                "session %s ToolCallTask %r already exists with "
                "record_seq=%d (this attempt computed %d) - treated as a "
                "repark replay without record_seq comparison (strict=False "
                "call site, see this function's own docstring on why "
                "record_seq legitimately differs there)",
                session_id, task.id, existing.record_seq, task.record_seq,
            )
            return
        # Deterministic while the row is there: it is still there when the turn runs again, and a re-run gets past it
        # only with a record_seq that matches by chance, the adoption this doctrine refuses. A row that refused the
        # create but is gone on read lost a race with a delete, which is no reason to end the turn.
        error = RuntimeError if existing is None else TurnInvariantError
        raise error(
            f"session {session_id} ToolCallTask {task.id!r} already exists "
            "with record_seq="
            f"{existing.record_seq if existing is not None else '<gone>'} "
            f"but this attempt computed record_seq={task.record_seq} - not "
            "a crash-retry replay (record_seq must match for that); "
            "something else created a conflicting row"
        ) from None


async def materialize_pending_tool_wait_rows(
    storage_provider: "Any",
    claim_engine: "Any | None",
    session_id: str,
    turn_no: int,
    coalesce_state: "_CoalesceState",
    parked_at: datetime,
    pending_tool_waits: "list[dict[str, Any]]",
    *,
    strict: bool = True,
    run_as: "PrincipalRef | None" = None,
) -> list[str]:
    """Create the ``ToolCallTask`` rows of every co-pending tool_wait batch in a graph checkpoint (one per node) and
    return each batch's wake key. A batch whose id does not parse gets no key (logged and counted, never guessed) and is
    left out; its rows are still created. ``strict`` (dispatch's original park): every scoped id must have a durable
    TOOL_CALL record, else it raises. ``strict=False`` (repark): carried-over entries are skipped. Grouped per node,
    never flattened, so one gated call's siblings do not block another's.
    """
    from primer.int.claim import CLAIM_PRIORITY_RESUME, ClaimKind
    from primer.model.tool_call_task import (
        ToolCallTask,
        ToolCallTaskState,
        external_call_id,
        tool_call_task_id,
    )
    from primer.session.yields import tool_wait_event_key_or_none

    if not pending_tool_waits:
        return []
    task_storage = storage_provider.get_storage(ToolCallTask)
    wake_keys: list[str] = []
    for pw in pending_tool_waits:
        skipped: set[str] = set()   # ids of this entry whose rows an EARLIER park created (non-strict only)
        # An entry's ids are SCOPED when this park produced it and already QUALIFIED when it is carried over from an
        # earlier park (the checkpoint stores the qualified form). The transcript records are keyed on the scoped id,
        # the rows, leases and batch lists on the qualified one; both forms normalise here.
        call_ids: dict[str, str] = pw.get("call_ids") or {}
        waits: dict[str, list[str]] = pw.get("after") or {}
        repeatable: set[str] = set(pw.get("repeatable") or [])
        outstanding_scoped = [
            external_call_id(i, session_id) for i in pw["outstanding_task_ids"]
        ]
        notifying_scoped = [
            external_call_id(i, session_id) for i, _ in pw["notifying_results"]
        ]
        node_batch_ids = [
            tool_call_task_id(session_id, i)
            for i in [*outstanding_scoped, *notifying_scoped]
        ]
        for scoped_id in outstanding_scoped:
            record_seq = coalesce_state.tool_call_record_seq.get(scoped_id)
            tool_name = coalesce_state.tool_call_record_name.get(scoped_id)
            if record_seq is None or tool_name is None:
                if not strict:
                    skipped.add(scoped_id)
                    continue
                raise TurnInvariantError(
                    f"session {session_id} pending tool_wait node "
                    f"{pw['node_id']!r} outstanding task {scoped_id!r} has "
                    "no matching TOOL_CALL record in this turn's "
                    "coalesce_state - the durable-append-before-claimable "
                    "invariant broke"
                )
            await _create_tool_call_task_idempotent(
                task_storage,
                ToolCallTask(
                    id=tool_call_task_id(session_id, scoped_id),
                    session_id=session_id,
                    turn_no=turn_no,
                    tool_name=tool_name,
                    state=ToolCallTaskState.QUEUED,
                    record_seq=record_seq,
                    call_id=call_ids.get(scoped_id),
                    created_at=parked_at,
                    batch_task_ids=node_batch_ids,
                    after=[tool_call_task_id(session_id, waited) for waited in waits.get(scoped_id, [])],
                    repeatable=scoped_id in repeatable,
                    run_as=run_as,
                ),
                session_id=session_id,
                strict=strict,
            )
            if claim_engine is not None:
                await claim_engine.upsert(
                    ClaimKind.TOOL_CALL, tool_call_task_id(session_id, scoped_id),
                    priority=CLAIM_PRIORITY_RESUME,
                )
        for notifying_id, result_dict in pw["notifying_results"]:
            scoped_id = external_call_id(notifying_id, session_id)
            record_seq = coalesce_state.tool_call_record_seq.get(scoped_id)
            tool_name = coalesce_state.tool_call_record_name.get(scoped_id)
            if record_seq is None or tool_name is None:
                if not strict:
                    skipped.add(scoped_id)
                    continue
                raise TurnInvariantError(
                    f"session {session_id} pending tool_wait node "
                    f"{pw['node_id']!r} notifying result {scoped_id!r} has "
                    "no matching TOOL_CALL record in this turn's "
                    "coalesce_state - the durable-append-before-claimable "
                    "invariant broke"
                )
            await _create_tool_call_task_idempotent(
                task_storage,
                ToolCallTask(
                    id=tool_call_task_id(session_id, scoped_id),
                    session_id=session_id,
                    turn_no=turn_no,
                    tool_name=tool_name,
                    state=ToolCallTaskState.DONE,
                    record_seq=record_seq,
                    call_id=call_ids.get(scoped_id),
                    created_at=parked_at,
                    finished_at=parked_at,
                    result_state=dict(result_dict),
                    batch_task_ids=node_batch_ids,
                ),
                session_id=session_id,
                strict=strict,
            )
        # Store the QUALIFIED id in the entry (the dict parked in the checkpoint), so blob, rows and leases agree. An id
        # this call SKIPPED (an earlier park made its rows) keeps its stored form: a park written before ids were
        # qualified has rows under the BARE id, and a rewritten entry would make the next wake find nothing.
        def _stored(original: str, scoped: str) -> str:
            return original if (scoped in skipped and original == scoped) else tool_call_task_id(session_id, scoped)

        pw["outstanding_task_ids"] = [
            _stored(original, scoped)
            for original, scoped in zip(pw["outstanding_task_ids"], outstanding_scoped)
        ]
        pw["notifying_results"] = [
            (_stored(original, external_call_id(original, session_id)), r)
            for original, r in pw["notifying_results"]
        ]
        wake_key = tool_wait_event_key_or_none(session_id, scoped_task_id=node_batch_ids[0], site="materializer")
        if wake_key is not None:
            wake_keys.append(wake_key)
    return wake_keys


def infer_agent_phase(event: StreamEvent) -> str | None:
    """The agent_phase a raw StreamEvent implies, or None. Reads the RAW event, before coalescing: the durable record of
    a delta comes only at a flush point, far too late for a live phase.
    """
    if isinstance(event, ReasoningDelta):
        return "thinking"
    if isinstance(event, TextDelta):
        return "responding"
    if isinstance(event, ToolCallStart):
        return "executing"
    if isinstance(event, ToolCallEnd):
        return "thinking"
    if isinstance(event, (Done, Error)):
        return "waiting"
    if isinstance(event, ExtendedEvent) and isinstance(event.extended, _ModelRetry):
        return "thinking" if event.extended.answered else "retrying"
    return None


def next_try(event: StreamEvent) -> dict[str, Any]:
    """The row's ``retry_at`` and ``retry_reason`` for an event that says that the turn waits to ask its model again;
    nothing for any other event."""
    retry = event.extended if isinstance(event, ExtendedEvent) else None
    if not isinstance(retry, _ModelRetry) or retry.answered:
        return {}
    return {"retry_at": datetime.now(timezone.utc) + timedelta(seconds=retry.wait_seconds), "retry_reason": retry.code}


__all__ = [
    "WorkspaceMessageWriter", "WorkspaceWriteTimeout", "WorkspaceIO", "_CoalesceState", "configure_write_timeout",
    "next_try", "translate_stream_event", "stash_graph_scoped_ids", "publish_tick",
]
