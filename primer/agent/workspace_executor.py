"""Drive an :class:`Agent` over an :class:`AgentSession` in a workspace.

The :class:`WorkspaceAgentExecutor` is the workspace-backed executor.
State persists through :meth:`AgentSession.commit_state` (one git
commit per turn). The agent's tool list is composed from
:attr:`Agent.tools` PLUS :attr:`AgentSession.workspace_tools`, and
the agent's system prompt is extended with
:attr:`AgentSession.system_prompt_fragment` and then with the
workspace's ``agents.md`` (see :mod:`primer.workspace.instructions`).

Drives :class:`SessionStatus` transitions between turns and at
terminal events (RUNNING <-> WAITING <-> ENDED) based on the LLM's
``Done.stop_reason`` and the pattern of tool calls.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import ValidationError

from primer.agent.base import _BaseAgentExecutor, refuse_compaction_summaries
from primer.agent.compaction import CompactionStrategy, effective_budget
from primer.agent.context_edits import AnchoredMessage, edit_from_dict, edit_to_dict
from primer.agent.tool_manager import ToolExecutionManager
from primer.model.chat import CompactionSummary, Message, TextPart
from primer.model.except_ import ConflictError
from primer.model.graph import build_execution_context
from primer.model.workspace_session import (
    SessionMessageKind,
    SessionMessageRecord,
    SessionStatus,
    _UserInputWaiting,
)
from primer.model.yield_ import ToolWaitPark, YieldToWorker
from primer.session.persistence import WorkspaceWriteTimeout
from primer.workspace.instructions import workspace_instructions_parts


class _EventLog(Protocol):
    """The slice of the dispatch layer's event-log writer the executor writes beside: a compaction marker's seq, and the
    flush that puts the records the turn has numbered ahead of its Message lines."""

    async def reserve_seq(self) -> int: ...

    async def flush(self) -> None: ...


if TYPE_CHECKING:
    from primer.agent.context_edits import HistoryEdit
    from primer.agent.loop import PromptGuard
    from primer.agent.soft_compaction import SoftCompactionGuard
    from primer.int.artifact_storage import ArtifactStorage
    from primer.int.llm import LLM
    from primer.model.agent import Agent
    from primer.model.principal import PrincipalRef
    from primer.model_profile import ResolvedModel
    from primer.workspace.message_log import LogView
    from primer.workspace.session import AgentSession


logger = logging.getLogger(__name__)


@dataclass
class _SoftTurn:
    """The soft-compaction state of one workspace turn (compaction controls, section 4.6).

    ``next_anchor`` is the anchor stream's length when the turn started (the log view the
    guard was built from); ``records`` are the turn's queued context edits, each with the
    number the guard's counter held when the edit was made and the event's figures. They
    are held -- not written -- until the turn's messages are written, so the commit can
    interleave them with the messages in stream order; a turn that never writes its
    messages writes none of them. ``numbers`` is the live numbering the turn's messages
    held when a park split them from the guard (review P1): the resume's fresh executor
    carries them back so its commit interleaves the records under the same numbers.
    ``rebase_point`` is the floor a mid-turn overflow rebase moved the guard's counter
    onto (review G1): a park after the recovery carries post-rebase records whose numbers
    are already in the log's anchor coordinates, so the resume's commit translates them
    from that floor, not from the turn's start.
    """

    next_anchor: int
    records: list[tuple["HistoryEdit", int, int, int]] = field(default_factory=list)
    guard: "SoftCompactionGuard | None" = None
    numbers: "list[int] | None" = None
    rebase_point: int | None = None


def _anchor_history(history: list[Message], view: "LogView") -> "list[AnchoredMessage]":
    """The turn's prompt history with each message's anchor from the log's fold (compaction controls).

    The guard's view is built from this, so it must be message-for-message the prompt's history portion
    (the guard slices the prompt's rest off it). The fold holds the same lines -- the prompt's history is
    the fold's projection -- except a compaction this turn whose snapshot predates a steer: the carried
    lines the steer wrote after the snapshot sit in the fold but not in this turn's prompt (they show on
    the next turn's, where they take exactly these anchors), so they are skipped. A message the fold does
    not hold (the history changed under the turn) takes ``None``: it renders as is and cannot be named.
    """
    anchored = view.anchored_history
    out: list[AnchoredMessage] = []
    j = 0
    for m in history:
        while j < len(anchored):
            candidate = anchored[j]
            if candidate.message is m or candidate.message == m:
                break
            # A summary pair that differs only in whitespace: the marker stores the stripped text.
            if isinstance(m, CompactionSummary) and isinstance(candidate.message, CompactionSummary):
                break
            j += 1
        if j < len(anchored):
            out.append(anchored[j])
            j += 1
        else:
            out.append(AnchoredMessage(None, m))
    return out


class WorkspaceAgentExecutor(_BaseAgentExecutor):
    """Workspace-backed executor.

    Constructed against a live :class:`AgentSession`. The
    ``tool_manager`` MUST already include the session's workspace
    tools (typically built via
    :meth:`ToolExecutionManager.for_workspace`).
    """

    def __init__(
        self,
        *,
        agent: "Agent",
        llm: "LLM",
        llm_model: "ResolvedModel",
        tool_manager: ToolExecutionManager,
        session: "AgentSession",
        compaction: CompactionStrategy | None = None,
        principal: str | None = None,
        identity: "PrincipalRef | None" = None,
        artifact_storage: "ArtifactStorage | None" = None,
        turn_no: int | None = None,
        tool_calls_as_claims_enabled: bool = False,
        workspace_instructions: str | None = None,
        session_base_prompt: str | None = None,
        autonomous: bool = False,
        workspace_is_prime: bool = False,
    ) -> None:
        # The session's launch-time base prompt (Wiki First W4) comes FIRST
        # in the composite: it is standing material for this session's own
        # agent, ahead of the agent's own prompt and the workspace fragment.
        # A blank or absent one leaves the composite exactly as before.
        base_parts = [session_base_prompt] if session_base_prompt else []
        # Extend the agent's system prompt with the workspace fragment
        # so the LLM sees workspace-tool documentation in its system
        # context, then with the workspace's agents.md (the text the
        # worker read for THIS turn's build; ``None`` when the workspace
        # has none). This produces a *new* Agent instance with the
        # combined prompt; the original agent definition is unchanged.
        #
        # Copy the agent and replace ONLY the system prompt. This used to rebuild
        # it from eight named fields, so every other field fell back to its default:
        # an operator-set ``max_tool_turns`` became 50 and ``compaction_tool_access``
        # became False in every workspace session, silently. ``deep=True`` keeps the
        # copy from sharing its lists with the registry entity it came from.
        composite_system_prompt = [
            *base_parts,
            *agent.system_prompt,
            session.system_prompt_fragment,
            *workspace_instructions_parts(agent, workspace_instructions),
        ]
        composite_agent = agent.model_copy(
            update={"system_prompt": composite_system_prompt}, deep=True,
        )
        super().__init__(
            agent=composite_agent,
            llm=llm,
            llm_model=llm_model,
            tool_manager=tool_manager,
            compaction=compaction,
            principal=principal,
            artifact_storage=artifact_storage,
            turn_no=turn_no,
            tool_calls_as_claims_enabled=tool_calls_as_claims_enabled,
        )
        self._session = session
        # The row's interactive-vs-autonomous signal for this turn (the builder reads it from the
        # session row via primer.session.autonomy; the runtime session slot carries no such flag).
        # ``_turn_is_autonomous`` reports it to the loop's turn-continuation gate.
        self._autonomous = autonomous
        self._execution_context = build_execution_context(
            surface="workspace",
            workspace_id=session.workspace_id,
            session_id=session.session_id,
            principal=principal,
            identity=identity,
            workspace_is_prime=workspace_is_prime,
        )
        # Trailing :class:`Done.stop_reason` from the most recent
        # :meth:`invoke` call. ``None`` until the first invoke completes.
        # The worker pool's post-turn status mapper reads this to decide
        # whether the session should re-enqueue (``RUNNING``) or wait
        # for inspection (``WAITING``) when the executor exits without
        # having explicitly set the session status itself.
        self.last_done_reason: str | None = None
        # What the compaction window's snapshot read already says about the newest compaction, for the
        # ``_last_compaction`` call that follows it in the same invoke (one read of the file, not two),
        # and the newest assistant message this invoke persisted, for the end-of-turn question check
        # (no third read of the whole history to find it).
        self._window_last_compaction: "tuple[int | None, tuple[str, str] | None] | None" = None
        # The token of the compaction window this executor opened last (see ``LocalStateRepo.begin_compaction``): the close of
        # that window passes it back, so a close that outlives its turn cannot clear a later turn's window.
        self._window_token: int = 0
        self._persisted_assistant: Message | None = None
        # The turn's event-log writer, bound by the dispatch layer when it has one (see
        # :meth:`bind_event_log`); ``None`` for an executor driven on its own.
        self._event_log: "_EventLog | None" = None
        # The turn's queued context-edit records (compaction controls, section 4.6), set by
        # :meth:`_soft_compaction_guard` and consumed by :meth:`_persist_turn` (or the
        # failed-turn chokepoint that routes through it); ``None`` when the agent has no
        # ``soft_compaction`` or the turn ran no guard.
        self._soft_turn: "_SoftTurn | None" = None
        # The anchors the most recent compaction marker's kept tail holds in the log's anchor
        # stream (compaction controls). The overflow recovery reads it to rebase the soft guard
        # on the compacted history (review F3); ``None`` until a marker with anchors is written.
        self._last_kept_tail_anchors: list[int] | None = None

    @property
    def session(self) -> "AgentSession":
        return self._session

    def bind_event_log(self, writer: "_EventLog | None") -> None:
        """Bind the turn's event-log writer (post-construction, like ``bind_scoped_call_resolver``:
        the dispatch layer only has the writer once the executor exists). A compaction marker then
        takes its seq from the writer, so it cannot collide with the events the writer buffers."""
        self._event_log = writer

    # ---- Subclass hooks --------------------------------------------------

    async def _load_history(self) -> list[Message]:
        """Read every message from the session's ``messages.jsonl``."""
        return await self._read_messages_jsonl()

    async def _persist_turn(self, turn_messages: list[Message]) -> None:
        """Append ``turn_messages`` to ``messages.jsonl`` via ``commit_state``.

        This is itself a read-modify-rewrite: ``_rewrite_log`` reads the
        current file and ``commit_state`` writes the whole thing back. The
        session's messages lock is held across BOTH so a concurrent writer
        (an ``append_instruction`` steer, or a streamed event row) cannot
        land in the read->rewrite gap and be silently truncated by the
        rewrite (see arch-review batch 1, MEDIUM-1).

        Lock order is ``messages_lock -> _commit_lock`` (commit_state takes
        the latter internally), matching every other acquirer, and nothing
        inside this critical section appends to messages.jsonl, so the
        non-reentrant lock cannot be re-taken by this task.

        The turn's event-log writer is flushed first, when one is bound (AG-M2): a Message line carries no seq and is
        tagged with the last seq before it, so lines written ahead of the records the writer still buffers were tagged
        with the turn's user_input seq, and a rewind to it left the answer in the model's history. The writer takes the
        messages lock itself, so the flush runs before ours (as ``reserve_seq`` does for a compaction marker).

        The turn's queued context-edit records (compaction controls, section 4.6) ride the SAME commit, interleaved
        in stream order: a replace's record sits just before the first message numbered after its summary's number,
        and a delete's just before the first message numbered at or after the moment it was made, so the log's
        fold re-anchors the turn exactly the way the guard's numbers showed it. A turn that never writes its
        messages (a park, a failure with no completed rounds) writes none of them.
        """
        refuse_compaction_summaries(turn_messages, "messages.jsonl")
        soft = self._soft_turn
        if soft is not None and soft.records and self._event_log is not None:
            # The records' seqs come from the turn's writer, reserved now (each reserve flushes what is
            # buffered, so the turn's event records all sit ahead of them in the log, in seq order). A
            # steer that completes in the gap between this reserve and the messages lock below lands its
            # line BEFORE the records' lines but with a HIGHER seq: the anchors stay correct (``s`` is
            # re-read under the lock), only the seq-versus-position order inverts, so a rewind to a seq
            # between the two would keep the records and drop the steer that moved them. Pre-existing
            # shape: the mid-turn marker's own reserve shares the same gap. Noted, behaviour unchanged.
            reserved = [await self._event_log.reserve_seq() for _ in soft.records]
        else:
            reserved = None
        if self._event_log is not None:
            try:
                await self._event_log.flush()
            except WorkspaceWriteTimeout:
                # The writer gave up on the workspace and logged what it lost; the turn's messages are still written.
                logger.warning(
                    "session %s: the turn's records were not made durable before its messages", self._session.session_id,
                )
        async with self._session.messages_lock:
            if soft is not None and soft.records:
                new_messages: list[Message | SessionMessageRecord] = await self._soft_interleaved(soft, turn_messages, reserved)
            else:
                new_messages = list(turn_messages)
            newest_assistant = next((m for m in reversed(turn_messages) if m.role == "assistant"), None)
            excerpt = _summary_excerpt_from_messages(turn_messages)
            sid_short = self._session.session_id[-12:]
            if excerpt:
                subject = f"turn[{sid_short}]: {excerpt}"
            else:
                subject = f"turn[{sid_short}]: assistant turn"
            await self._commit_messages(summary=subject, op="message", new_messages=new_messages)
            if newest_assistant is not None:
                self._persisted_assistant = newest_assistant
        # The commit succeeded. The turn's messages are durable, so the queued
        # rows this turn delivered leave the queue now (at-least-once, see
        # primer.session.mid_turn_steer.MidTurnSteers.settle). A turn that
        # never gets here leaves them queued, and a later turn delivers them
        # again.
        await self.settle_steers()
        self._soft_turn = None

    async def _soft_interleaved(
        self, soft: _SoftTurn, turn_messages: list[Message], reserved: list[int] | None
    ) -> list[Message | SessionMessageRecord]:
        """The turn's messages and its queued edit records as ONE commit's lines, interleaved in stream order.

        The fold counts the anchor stream as it reads the log (a Message line and a replace record take a
        number each, at their position), so a record must sit where the fold's counter gives back the numbers
        the guard showed: a replace stands its summary in at its placement, so it goes just before the first
        message numbered after it; a delete takes no number of its own, so it goes just before the first
        message numbered at or after the moment it was made (spec section 4.6). A steer another writer put in
        the log while the turn ran sits ahead of the turn's lines, so the turn's numbers and the records' are
        translated up by its length (``s``) before the lines go out -- but a mid-turn overflow rebase already
        moved the guard's counter onto the marker's post position, and the marker dropped every record queued
        before it: a rebased guard's records are in the log's anchor coordinates already, so ``s`` then
        counts only the lines written AFTER the marker (the steers drained past it) and the placement is
        compared unshifted -- the same translation applies to the placement and to every turn number, so it
        cancels in the position test (review G1).
        """
        view = await self._log_view()
        # A live turn reads the floor off its guard (set by the rebase); a resumed park has
        # no guard, so the floor travels in the park state (review G1).
        rebase = soft.guard.rebase_point if soft.guard is not None else soft.rebase_point
        if rebase is not None:
            # The rebase's floor is where the fold continues past the marker's kept tail; only the lines
            # the fold wrote after the marker (the drained steers) move the stream from there (review G1).
            base = rebase
            s = view.next_anchor - rebase
        else:
            base = soft.next_anchor
            s = view.next_anchor - base
        if s < 0:
            # A rewind (or another rewrite) took part of the stream back while the turn ran; the guard
            # already showed the turn's changed messages as unnameable, so the records go out unshifted.
            logger.warning(
                "session %s: the log's stream shrank under a soft-compaction turn; writing its records unshifted",
                self._session.session_id,
            )
            s = 0
        numbers = (
            soft.guard.turn_message_numbers
            if soft.guard is not None
            else list(soft.numbers or ())
        )
        now = datetime.now(timezone.utc)
        lines: list[Message | SessionMessageRecord] = []
        # (placement, its index in the queue, whether the record takes a stream slot of its own): creation
        # order is the placement order, the guard's counter only advances. The placement is the guard's
        # OWN number at the moment the edit was made -- the SAME coordinate as the turn's numbers below --
        # so the position test compares them directly. The ``s`` translation (steers written after the
        # baseline) applies to both sides of the fold equally and cancels here; it is applied to the
        # PERSISTED anchors and summary anchor in ``_history_edit_record``, where the guard's numbers
        # must become the fold's numbers (review G1).
        pending: list[tuple[int, int, bool]] = [
            (placed_at, i, saved.op == "replace")
            for i, (saved, placed_at, _before, _after) in enumerate(soft.records)
        ]

        def _before(message_number: int | None) -> bool:
            placement, _i, takes_slot = pending[0]
            # A replace's summary takes the placement's number, so the record sits before the first message
            # numbered after it; a delete was made when the counter held the placement, so the first message
            # numbered after it carries the placement itself. An unnumbered message (one the guard never
            # numbered) sits after everything the guard numbered.
            if message_number is None:
                return True
            return message_number > placement if takes_slot else message_number >= placement

        for j, m in enumerate(turn_messages):
            num = numbers[j] if j < len(numbers) else None
            while pending and _before(num):
                _placement, i, _takes_slot = pending.pop(0)
                seq = reserved[i] if reserved is not None else view.max_seq + 1 + i
                lines.append(self._history_edit_record(soft, i, s, base, now, seq))
            lines.append(m)
        for _placement, i, _takes_slot in pending:
            seq = reserved[i] if reserved is not None else view.max_seq + 1 + i
            lines.append(self._history_edit_record(soft, i, s, base, now, seq))
        return lines

    def _history_edit_record(
        self, soft: _SoftTurn, i: int, s: int, base: int, now: datetime, seq: int
    ) -> SessionMessageRecord:
        """Queued edit ``i`` as its ``history_edit`` record: the payload replay applies after the last
        compaction marker and the session's history-edited event carries (its op, count and the guard's
        measured figures), translated to the final numbers when a steer moved the stream (``s`` > 0)."""
        saved, _placed_at, tokens_before, tokens_after = soft.records[i]
        anchors = [a + s if a >= base else a for a in saved.anchors]
        payload: dict[str, Any] = {
            "op": saved.op,
            "anchors": anchors,
            "count": len(anchors),
            "tokens_before": tokens_before,
            "tokens_after": tokens_after,
            # A replace stands its summary in at the anchor the guard showed: the fold counts the
            # record's slot where this line sits, so writer and replay agree.
            **({"text": saved.text, "summary_anchor": saved.summary_anchor + (s if saved.summary_anchor >= base else 0)} if saved.op == "replace" and saved.summary_anchor is not None else {}),
            "created_at": now.isoformat(),
        }
        return SessionMessageRecord(
            seq=seq,
            kind=SessionMessageKind.HISTORY_EDIT,
            payload=payload,
            created_at=now,
        )

    async def inject_resume_messages(
        self, messages: list[Message],
    ) -> None:
        """Append ``messages`` to the session's history without driving
        a new turn.

        The worker pool's resume path calls this with the
        [assistant_message_with_tool_use, tool_result_message] pair
        rehydrated from ParkedState. After persistence the worker
        clears the park columns and re-enqueues the session;
        a subsequent normal claim picks up and runs the next LLM
        turn against the augmented history.

        Thin wrapper around ``_persist_turn`` so the worker doesn't
        have to reach into a protected method. No status mutation —
        the worker drives the session through the scheduler API.
        """
        if not messages:
            return
        await self._persist_turn(messages)

    def soft_park_state(self) -> "dict[str, Any] | None":
        """The turn's soft-compaction state for a park (review P1): a parked turn is written
        LATER, by the resume, so its queued records and the live numbering they were made under
        travel with the park -- the resume's fresh executor restores them before its commit
        interleaves the records with the turn's messages. ``None`` when the turn queued no
        edit: the resume then writes the turn's messages alone, as before.
        """
        soft = self._soft_turn
        if soft is None or not soft.records:
            return None
        numbers = (
            soft.guard.turn_message_numbers
            if soft.guard is not None
            else list(soft.numbers or ())
        )
        # The rebase's floor (review G1): a park after a mid-turn overflow recovery carries
        # post-rebase records whose numbers are already in the log's anchor coordinates, so
        # the resume's commit must translate them from the floor, not the turn's start.
        rebase_point = soft.guard.rebase_point if soft.guard is not None else soft.rebase_point
        return {
            "next_anchor": soft.next_anchor,
            "numbers": numbers,
            "rebase_point": rebase_point,
            "records": [
                {
                    "edit": edit_to_dict(saved),
                    "placed_at": placed_at,
                    "tokens_before": tokens_before,
                    "tokens_after": tokens_after,
                }
                for saved, placed_at, tokens_before, tokens_after in soft.records
            ],
        }

    def restore_soft_park_state(self, state: "dict[str, Any] | None") -> None:
        """The park's other half (review P1): the resume's executor is fresh, so the parked
        turn's queued records and numbering come back to it -- ``_persist_turn`` then
        interleaves the records with the turn's messages in stream order under the parked
        numbers, and the next turn's fold reproduces the guard's numbering exactly.

        A damaged blob (a missing key, a non-numeric figure, a malformed record) is DROPPED
        with one warning and the turn resumes with no restored edits (the pre-field
        behaviour), instead of raising at the resume site (review N3): the blob is
        platform-written, so damage is out-of-band, and failing the resume over it would lose
        the turn's already-run rounds."""
        if not state:
            return
        try:
            next_anchor = int(state["next_anchor"])
            records = [
                (
                    edit_from_dict(rec["edit"]),
                    int(rec["placed_at"]),
                    int(rec["tokens_before"]),
                    int(rec["tokens_after"]),
                )
                for rec in state["records"]
            ]
            numbers = [int(n) for n in state.get("numbers") or ()]
            # The rebase's floor (review G1): absent on a park from before the field (no rebase
            # then); present but malformed is damage like any other and drops the whole blob.
            raw_rebase = state.get("rebase_point")
            rebase_point = int(raw_rebase) if raw_rebase is not None else None
        except (KeyError, ValueError, TypeError, ValidationError) as exc:
            logger.warning(
                "session %s: the park's soft_state is damaged (%s); resuming with no restored edits",
                self._session.session_id,
                exc,
            )
            return
        self._soft_turn = _SoftTurn(
            next_anchor=next_anchor,
            records=records,
            guard=None,
            numbers=numbers,
            rebase_point=rebase_point,
        )

    async def _replace_compacted_head(
        self,
        compacted: list[Message],
        *,
        summary_message: "Message | None" = None,
        tokens_before: int = 0,
        tokens_after: int = 0,
        outcome: str = "summarised",
        unreducible: str | None = None,
        trigger_tokens: int | None = None,
        fixed_overhead_tokens: int = 0,
        summary_input_reduced: "dict[str, int] | None" = None,
        snapshot: "list[Message] | None" = None,
    ) -> "list[Message]":
        """Record a compaction by APPENDING one ``compaction_marker`` record.

        ``messages.jsonl`` is APPEND-ONLY: this NEVER whole-file-replaces the
        file (the old behaviour, which wiped the event log and every
        pre-compaction message from the live file). Instead it appends ONE
        ``SessionMessageRecord`` of kind ``COMPACTION_MARKER`` whose payload
        mirrors the chat surface (primer/chat/executor.py). On the NEXT load,
        the two history readers (:meth:`_read_messages_jsonl` and
        :meth:`AgentSession.take_pending_messages`, both via
        :func:`reconstruct_compacted_history`) fold every Message line
        physically before the LAST marker into one synthetic assistant
        summary. The in-memory compacted history for THIS turn is already
        applied by the base loop; this hook only records the marker for future
        loads. Nothing is deleted.

        ``summary_message is None`` => pruning-only compaction (tier 1): there
        is nothing to summarise, so NO marker is written -- the (unpruned)
        Message lines stay live on disk and pruning is re-derived in-memory
        each turn. Writing an empty-summary marker would instead drop the
        pruned head entirely on the next load.

        The messages lock is held across the read+append so it cannot
        interleave with a concurrent O_APPEND event row or another full-file
        rewriter. The lock is NOT held across the compaction LLM call (that
        already completed before this hook runs).

        Message lines written AFTER ``snapshot`` was taken (a steer drained after an
        earlier marker in the same turn, a mid-turn steer before an overflow's forced
        compaction) are not in ``compacted``, and the marker folds every line before
        it: they are read again here, under the lock, and appended to the marker's kept
        tail, after the strategy's own tail.
        """
        if summary_message is None:
            return []
        # ``compacted`` is the kept messages with the summary at its place (CompactionStrategy._place):
        # in front, or after the user run that opened the turn when the turn's early rounds were
        # summarised. The marker must carry the kept messages too, or the next load folds them into
        # the summary along with every line before the marker (including the turn's own input), and
        # where the summary sits among them.
        at = next((i for i, m in enumerate(compacted) if m is summary_message), None)
        kept_tail = [m for i, m in enumerate(compacted) if i != at] if at is not None else []
        summary_after = at or 0
        summary_text = "".join(
            part.text
            for part in summary_message.parts
            if getattr(part, "type", None) == "text"
        ).strip()
        if not summary_text:
            return []
        # Through the turn's event-log writer when there is one: a marker written mid-turn (the overflow
        # recovery) would otherwise take the file's next seq while the writer's buffered events still
        # hold higher ones, and the next event the writer assigns would repeat the marker's. Reserving
        # the seq flushes what is buffered first and advances the writer past it. This takes the
        # messages lock itself, so it runs before ours.
        reserved = await self._event_log.reserve_seq() if self._event_log is not None else None
        async with self._session.messages_lock:
            view = await self._log_view()
            boundary_seq = view.max_seq
            strategy_tail = kept_tail
            carried = self._lines_after_snapshot(view.history, snapshot)
            kept_tail_anchors = self._kept_tail_anchors(
                view, strategy_tail, carried, snapshot, summary_after=summary_after,
            )
            kept_tail = [*strategy_tail, *carried]
            now = datetime.now(timezone.utc)
            marker = SessionMessageRecord(
                seq=reserved if reserved is not None else boundary_seq + 1,
                kind=SessionMessageKind.COMPACTION_MARKER,
                payload={
                    "summary": summary_text,
                    # Serialised exactly as a Message line is (model_dump_json), so
                    # the reader validates them with the same model.
                    **(
                        {"kept_tail_messages": [json.loads(m.model_dump_json()) for m in kept_tail]}
                        if kept_tail else {}
                    ),
                    # The anchors the tail holds in the log's anchor stream (compaction controls),
                    # parallel to the messages above: the reader re-anchors the tail exactly as
                    # counted here, so an edit that names one of them stays valid across the compaction.
                    **(
                        {"kept_tail_anchors": kept_tail_anchors}
                        if kept_tail_anchors else {}
                    ),
                    **({"summary_after": summary_after} if summary_after and kept_tail else {}),
                    "replaced_from_seq": 1,
                    # Message lines are seqless, so physical position in the
                    # append-only file IS the boundary; ``replaced_to_seq`` is
                    # the last event-log seq at/before the marker, recorded so
                    # tap/UI consumers know the seq-space boundary too.
                    "replaced_to_seq": boundary_seq,
                    "model": self._model.model_name,
                    "tokens_before": tokens_before,
                    "tokens_after": tokens_after,
                    # The verdict, in the record: ``insufficient`` means the summary stands and
                    # the compacted prompt is still at or over ``trigger_tokens``.
                    "outcome": outcome,
                    "unreducible": unreducible,
                    "trigger_tokens": trigger_tokens,
                    # ``tokens_before`` / ``tokens_after`` and the trigger count this part of the
                    # prompt too (system prompt and tool schemas): it is no history's to give back.
                    "fixed_overhead_tokens": fixed_overhead_tokens,
                    # Only when the summariser's own call overflowed (A.4): what was done about it (its input
                    # reduced, or its tool loop ended early), so the summary is not read as a summary of the
                    # whole head.
                    **({"summary_input_reduced": summary_input_reduced} if summary_input_reduced else {}),
                    "created_at": now.isoformat(),
                },
                created_at=now,
            )
            summary = f"{self._session.session_id}: compaction marker"
            await self._append_log_record(summary, (marker.model_dump_json() + "\n").encode())
            # The marker supersedes everything written before it, and the turn's queued records name
            # anchors in that superseded region (spec section 4.6): a later marker voids every edit
            # made before it, so the turn's records drop here, not at its commit. The guard's own
            # view keeps the edits, and the overflow recovery rebases the guard on this marker's
            # compacted history (its kept-tail anchors are kept for that rebase, review F3).
            self._last_kept_tail_anchors = kept_tail_anchors
            if self._soft_turn is not None:
                self._soft_turn.records.clear()
        return carried

    def _lines_after_snapshot(
        self, current: "list[Message]", snapshot: "list[Message] | None",
    ) -> list["Message"]:
        """The Message lines in the persisted history that ``snapshot`` does not hold.

        ``snapshot`` is the history the compaction was computed from, which is a prefix of
        what the reader returns now unless something rewrote the history meanwhile (another
        marker, a rewind); the roles are compared to notice that, and then nothing is added
        rather than something wrong."""
        if not snapshot:
            return []
        if len(current) <= len(snapshot):
            return []
        if [m.role for m in current[: len(snapshot)]] != [m.role for m in snapshot]:
            logger.warning(
                "session %s: the history changed under a compaction (another marker or a rewind); "
                "not carrying lines written since its snapshot",
                self._session.session_id,
            )
            return []
        return list(current[len(snapshot):])

    def _kept_tail_anchors(
        self, view, strategy_tail: "list[Message]", carried: "list[Message]", snapshot: "list[Message] | None",
        *, summary_after: int = 0,
    ) -> "list[int] | None":
        """The anchors the marker's kept tail holds in the log's anchor stream (compaction controls), parallel to
        ``[*strategy_tail, *carried]``: the next fold hands the tail back exactly these anchors, so an edit that
        names one of them stays valid across the compaction.

        ``None`` -- and the marker omits the field, so the fold gives the tail its deterministic placeholders
        (Review Focus 4) -- when the tail's positions cannot be read off the fold: the snapshot is not a prefix of
        the history as it is now (a concurrent rewrite), or a tail position holds an unanchored message (an older
        marker's synthetic summary reached the tail).

        The tail is ``[*strategy_tail, *carried]``. ``strategy_tail`` is the compaction's kept whole, whose newest
        units are the turn's own rounds (kept whole at the end by the forced compaction) and whose older part is
        the pre-turn kept whole (the head user run and the newest pre-turn rounds); ``carried`` is the lines written
        to the log after the snapshot (a mid-turn steer, before the turn's commit). Each takes the anchor it will
        hold in the log's anchor stream: the pre-turn messages their TRUE snapshot anchors (a non-contiguous
        selection, so read off by identity, not sliced from the snapshot's tail, review F2), the turn's rounds the
        guard's live numbers shifted PAST the carried lines (a steer written before the turn's commit numbers the
        turn's rounds after it, the same translation the queued records get, review F1), and the carried lines
        their fold anchors right after the snapshot.

        When ``summary_after`` > 0 the tail trim summarised the turn's EARLIER rounds and the kept tail is the
        turn's own [user run, newest rounds]: the user run keeps the turn's FIRST live numbers and the newest
        rounds keep their OWN last live numbers, so the turn's part takes two slices of the live numbers, not
        the contiguous run that follows the user run (whose numbers the summarised rounds held, review M1).
        Only when the turn opened with its user run (``turn_user_run`` > 0) is the kept tail's head part of the
        turn's live stream; a user run the trim kept that belongs to the PRE-turn history is in the pre-turn
        part, read off by identity, and the turn's part stays the live numbers' contiguous tail.
        """
        if not strategy_tail and not carried:
            return None
        if not snapshot or len(view.anchored_history) < len(snapshot):
            return None
        if [m.role for m in view.history[: len(snapshot)]] != [m.role for m in snapshot]:
            logger.warning(
                "session %s: the history changed under a compaction; the marker's kept tail "
                "carries no anchors (the fold gives it deterministic ones)",
                self._session.session_id,
            )
            return None
        guard = self._soft_turn.guard if self._soft_turn is not None else None
        turn_numbers = guard.turn_message_numbers if guard is not None else []
        user_run = guard.turn_user_run if guard is not None else 0
        t = min(len(strategy_tail), len(turn_numbers))
        head = len(strategy_tail) - t
        snapshot_anchored = view.anchored_history[: len(snapshot)]
        snapshot_anchors = {id(am.message): am.anchor for am in snapshot_anchored}
        anchors: list[int] = []
        # Pre-turn part: each kept message's TRUE anchor in the snapshot. The part is a non-contiguous
        # selection (the head user run plus the newest pre-turn rounds), so a slice of the snapshot's
        # tail would take the wrong anchors (review F2).
        for m in strategy_tail[:head]:
            if id(m) in snapshot_anchors:
                anchor = snapshot_anchors[id(m)]
            else:
                match = next((a for a in snapshot_anchored if a.message == m), None)
                anchor = match.anchor if match is not None else None
            if anchor is None:
                return None
            anchors.append(anchor)
        # Turn's part: the guard's live numbers, shifted PAST the carried lines (review F1). When the
        # tail trim summarised the turn's own earlier rounds the kept tail is [user run, newest rounds]:
        # the user run keeps the turn's FIRST live numbers and the newest rounds keep their OWN last
        # live numbers -- two slices, not the contiguous run after the user run, whose numbers the
        # summarised rounds held (review M1).
        if summary_after and user_run and t == len(strategy_tail) and user_run < len(strategy_tail):
            kept = len(strategy_tail) - user_run
            turn_part = [*turn_numbers[:user_run], *turn_numbers[len(turn_numbers) - kept :]]
        else:
            turn_part = turn_numbers[len(turn_numbers) - t :]
        for n in turn_part:
            anchors.append(n + len(carried))
        # Carried lines: their fold anchors, right after the snapshot.
        for am in view.anchored_history[len(snapshot) : len(snapshot) + len(carried)]:
            if am.anchor is None:
                return None
            anchors.append(am.anchor)
        if len(anchors) != len(strategy_tail) + len(carried):
            return None
        return anchors

    # ---- Soft compaction (compaction controls) --------------------------------

    async def _soft_compaction_guard(self, history: "list[Message]") -> "PromptGuard | None":
        """This turn's soft-compaction guard (compaction controls), or ``None`` when the agent has no
        ``soft_compaction`` setting. The history is the turn's prompt history re-anchored from the log's
        fold (the ``ctx__`` tools name those anchors, and a persisted edit is replayed against them), the
        budget is the model's usable context (the soft and hard triggers agree on the figure), and the
        ``persist`` callback queues each edit's record for the turn's commit (section 4.6).

        The guard numbers the current turn's messages too (section 4.3), continuing the stream from the
        log's length at the turn's start -- the same view the fold will count when the turn is written.
        """
        if self._agent.soft_compaction is None:
            return None
        from primer.agent.soft_compaction import SoftCompactionGuard

        view = await self._log_view()
        guard = SoftCompactionGuard(
            agent=self._agent,
            usable_tokens=effective_budget(self._model.context_length, self._compaction.reserved_output_tokens),
            system_count=1 if self._agent.system_prompt else 0,
            history=_anchor_history(history, view),
            edits=[],
            persist=self._persist_history_edit,
            hard_pct=int(round(self._compaction.trigger_ratio * 100)),
            next_anchor=view.next_anchor,
        )
        self._soft_turn = _SoftTurn(next_anchor=view.next_anchor, guard=guard)
        return guard

    async def _persist_history_edit(
        self, plan: "HistoryEdit", tokens_before: int, tokens_after: int, placed_at: int
    ) -> "HistoryEdit":
        """The turn's ``persist`` callback (compaction controls, section 4.6): the edit applies to the
        turn's view at once, but its record is QUEUED -- written with the turn's messages, interleaved in
        stream order, at the turn's commit. A replace's ``summary_anchor`` is the guard's number: the
        turn's next number at the moment the edit was made (``placed_at``: the same figure for a delete,
        where it is the record's position in the turn's commit). The session's history-edited event is
        the record's payload -- its op, count and the guard's measured figures -- which is what the tap
        maps the record to when the turn's commit lands it in the log.
        """
        import dataclasses

        saved = (
            dataclasses.replace(plan, summary_anchor=placed_at) if plan.op == "replace" else plan
        )
        if self._soft_turn is not None:
            self._soft_turn.records.append((saved, placed_at, tokens_before, tokens_after))
        return saved

    async def _open_compaction_window(self) -> list["Message"]:
        """Set the ``compacting`` flag AND snapshot history atomically.

        Both happen under the SAME per-session messages lock so a steer can
        never land between the snapshot and the flag: any steer either lands
        BEFORE (included in the snapshot, correctly summarised) or AFTER (sees
        the flag, is deferred and drained past the marker). The lock is
        released here -- it is NEVER held across the compaction LLM await.
        Returns the marker-aware history snapshot the base loop compacts.
        """
        async with self._session.messages_lock:
            token = self._window_token = self._session._state.begin_compaction(self._session.session_id)
            try:
                view = await self._log_view()
                if view.size == 0:
                    self._window_last_compaction = (None, None)
                    return []
                history, last = view.history, view.compaction
            except BaseException:
                # The callers open the window outside the try that closes it: a read that fails or is cancelled closes
                # it here, or the flag stays set and the next wake's message is held in memory (AG-M6). No steer can
                # have been deferred to it: the lock has been held since the flag was set.
                self._session._state.end_compaction(self._session.session_id, token)
                raise
            self._window_last_compaction = (last.tokens_after, last.noted)
            return history

    async def _close_compaction_window(self) -> "list[Message]":
        """Clear the ``compacting`` flag AND drain deferred steers; returns the steers applied.

        Held under the messages lock so the flag-clear + drain + append are
        atomic vs a concurrent :meth:`AgentSession.append_instruction`. Drained
        steers are appended (FIFO submission order) AFTER the compaction marker
        that :meth:`_replace_compacted_head` wrote earlier this turn, so the
        next load reads ``[summary(from marker), tail, steer...]``. The flag is
        cleared BEFORE the append so a failure there cannot strand the session
        in a permanently-compacting state.

        The steers are only *removed* from the queue after the write is
        durable: we peek, persist, and drain-on-success. If the append or
        commit raises (e.g. a git/IO failure, or ``commit_state`` raising
        ``ConflictError`` because a concurrent cancel just moved the session
        to ENDED) the steers stay queued and a later close re-attempts them --
        the whole point of Decision 5 is that a deferred steer is NEVER lost.
        The failure is logged, not re-raised, so it cannot mask the in-flight
        turn's own exception (this runs in ``invoke``'s ``finally``).
        """
        async with self._session.messages_lock:
            if not self._session._state.end_compaction(self._session.session_id, self._window_token):
                # Not this window's to close: a later turn on the session has opened its own (this close was chained to a
                # commit that outlasted its turn). Its flag stays set and the steers deferred so far belong to ITS close.
                logger.info(
                    "session %s: a stale compaction-window close is a no-op (a later window is open)",
                    self._session.session_id,
                )
                return []
            pending = self._session._state.peek_pending_steers(
                self._session.session_id
            )
            if not pending:
                return []
            try:
                await self._commit_messages(
                    summary=f"{self._session.session_id}: apply {len(pending)} deferred steer(s)",
                    op="user_instruction",
                    new_messages=pending,
                )
            except Exception:
                logger.exception(
                    "session %s: failed to persist %d deferred steer(s); "
                    "keeping them queued for the next compaction close",
                    self._session.session_id,
                    len(pending),
                )
                return []
            # Durable now -- safe to remove from the queue.
            self._session._state.drain_pending_steers(self._session.session_id)
            for _ in pending:
                logger.info(
                    "session %s: applied a steer deferred during compaction",
                    self._session.session_id,
                )
            return list(pending)

    async def _ensure_artifact_dir(self) -> None:
        """Best-effort create ``<workspace_root>/artifacts/<session_id>/``.

        Local repos only (sandbox repos have no local path and rely on
        create-on-write via the workspace write tool). Never fatal.
        """
        root = self._session.workspace_root
        if root is None:
            return
        artifact_dir = root / "artifacts" / self._session.session_id
        try:
            await asyncio.to_thread(
                artifact_dir.mkdir, parents=True, exist_ok=True
            )
        except OSError as exc:  # noqa: BLE001 -- best-effort, never fatal
            logger.warning(
                "session %s: best-effort artifact dir create failed: %s",
                self._session.session_id,
                exc,
            )

    # ---- Public surface override (drives session status) -----------------

    async def invoke(self, messages, *, response_format=None):
        """Drive the session through one user-driven turn."""
        await self._ensure_artifact_dir()
        # Pre-turn boundary checks against the session's lifecycle.
        status = await self._session.status()
        if status == SessionStatus.ENDED:
            raise ConflictError(
                f"cannot invoke ENDED session {self._session.session_id!r}"
            )
        if self._session.end_requested:
            await self._session.set_status(
                SessionStatus.ENDED,
                ended_reason="cancelled",
            )
            return
        if status == SessionStatus.PAUSED:
            await self._session.set_status(SessionStatus.RUNNING)
        elif status == SessionStatus.WAITING:
            # User responded; resume.
            await self._session.set_status(SessionStatus.RUNNING)

        last_done_reason: str | None = None
        # Reset the cached attribute up-front so a stale value from a
        # previous invoke can't leak into the post-turn status mapper.
        self.last_done_reason = None
        self._window_last_compaction = None
        self._persisted_assistant = None
        try:
            # ``aclosing``: when this generator is closed (dispatch does that on an error path) the inner
            # one must be closed NOW, not whenever the garbage collector gets to it, because its close is
            # where the turn's completed tool rounds are persisted.
            async with aclosing(super().invoke(messages, response_format=response_format)) as events:
                async for ev in events:
                    if ev.type == "done":
                        last_done_reason = ev.stop_reason  # type: ignore[union-attr]
                    yield ev
        except (YieldToWorker, ToolWaitPark):
            # A park (tool approval, ask_user, subscribe_to_trigger,
            # watch_files, sleep) is NOT a failure: the base executor raises
            # YieldToWorker to hand the turn back to the worker, which parks
            # the session row for resume. Let it propagate WITHOUT marking the
            # on-disk session slot ENDED/failed -- otherwise the slot is killed
            # at the gate and the resuming claim (especially a cross-process
            # worker that rehydrates the slot) hits "cannot commit state on
            # ENDED session" on inject_resume_messages (see FINDINGS F10/F10c).
            # ToolWaitPark (a claimable tool batch parked by the 7a flag) is the
            # same kind of hand-back, and is a plain Exception: without this arm
            # it fell through to the failure branch below.
            raise
        except Exception:
            try:
                await self._session.set_status(
                    SessionStatus.ENDED,
                    ended_reason="failed",
                )
            except Exception:  # noqa: BLE001 -- best-effort
                logger.warning(
                    "WorkspaceAgentExecutor: failed to set ENDED on error",
                    extra={"session_id": self._session.session_id},
                )
            raise

        # A max_tool_turns trip ends on the model's Done(tool_use) like a turn that is
        # mid-chain, and so does a max_turn_seconds trip (the turn ends between rounds,
        # on whatever the last round's Done carried): nothing will queue a continuation
        # after either, so publish the trip itself, or the status mapper reads "tool_use"
        # as RUNNING and the row rests RUNNING with no lease, which boot recovery re-arms
        # and resumes with no user input. The wall trip wins the attribution if both
        # flags were ever set (its check runs at the round boundary, before the cap's).
        if self.hit_turn_wall_clock:
            last_done_reason = "turn_wall_clock"
        elif self.hit_tool_turn_cap:
            last_done_reason = "tool_turn_cap"

        # Publish the trailing stop reason so the worker pool's
        # post-turn status mapper can read it without re-iterating.
        self.last_done_reason = last_done_reason

        # Post-turn status transition.
        if last_done_reason in ("tool_use", "tool_turn_cap", "turn_wall_clock"):
            return  # inner loop handled tool dispatch already (or stopped at the cap)
        if last_done_reason == "error":
            await self._session.set_status(
                SessionStatus.ENDED,
                ended_reason="failed",
            )
            return

        # Heuristic: if the assistant's final text ends with a question
        # mark, treat it as a user-input wait. Crude but workable for
        # v1; a structured ``ask_user`` tool replaces this in a future
        # spec.
        last_assistant_text = await self._fetch_last_assistant_text()
        if last_assistant_text and _ends_with_question(last_assistant_text):
            await self._session.set_status(
                SessionStatus.WAITING,
                waiting_state=_UserInputWaiting(
                    prompt=_extract_question(last_assistant_text),
                    queued_at=datetime.now(timezone.utc),
                ),
            )
            return
        # Otherwise the session stays RUNNING -- the next invoke will
        # continue the conversation.

    # ---- Internals -------------------------------------------------------

    def _turn_is_autonomous(self) -> bool:
        # The session row's interactive-vs-autonomous signal (primer/session/
        # autonomy.py, read at build time: one executor is built per turn): the
        # turn-continuation gate (primer/agent/loop.py) applies to self-driving
        # turns only - with a user present, the model ending the turn is the
        # correct thing.
        return self._autonomous

    def _append_only(self) -> bool:
        """Whether this session's log is written by appending (``WorkerConfig.session_log_append_only``, stage 2). A duck-typed session says no."""
        append_only = getattr(self._session, "append_only", None)
        return bool(append_only()) if callable(append_only) else False

    async def _append_log_record(self, summary: str, line: bytes) -> None:
        """Commit one record line (the compaction marker, a history edit): the line alone when the log is
        append-only, else the whole file rewritten from what was read. The caller holds the session's
        messages lock across this, either way."""
        if self._append_only():
            await self._session.commit_state(summary=summary, op="message", appends={"messages.jsonl": line})
        else:
            await self._rewrite_log(summary=summary, op="message", new_lines=line)

    async def _commit_messages(
        self, *, summary: str, op: str, new_messages: list[Message | SessionMessageRecord],
    ) -> None:
        """Add ``new_messages`` (Message lines and, beside them in stream order, the turn's context-edit
        records -- compaction controls, section 4.6) to ``messages.jsonl`` and commit: the new lines alone
        when the log is append-only, else the whole file rewritten from what was read. The caller holds
        the session's messages lock across this, either way."""
        if self._append_only():
            payload = ("\n".join(m.model_dump_json() for m in new_messages) + "\n").encode()
            await self._session.commit_state(summary=summary, op=op, appends={"messages.jsonl": payload})  # type: ignore[arg-type]
        else:
            await self._rewrite_log(summary=summary, op=op, new_lines=("\n".join(m.model_dump_json() for m in new_messages) + "\n").encode())

    async def _log_view(self):
        """The session's cached view of ``messages.jsonl`` (see :meth:`AgentSession.log_view`); a duck-typed session with no such method
        (a test double) gets a cache of this executor's own over its ``read_state_file``."""
        log_view = getattr(self._session, "log_view", None)
        if log_view is not None:
            return await log_view()
        from primer.workspace.message_log import MessageLogCache
        from primer.workspace.segments import SessionLog, StateRepoSource

        cache = self.__dict__.get("_own_log_cache")
        if cache is None:
            cache = self._own_log_cache = MessageLogCache()
        return await cache.view_log(SessionLog(StateRepoSource(self._session._state), f"sessions/{self._session.session_id}"))

    def _messages_jsonl_rel(self) -> str:
        """Return the ``messages.jsonl`` path relative to the state repo root.

        Forward-slash, ``.state``-relative (e.g.
        ``"sessions/sess-1/messages.jsonl"``) -- the contract of
        :meth:`StateRepo.read_state_file`, which both the local and sandbox
        (container/k8s) backends implement. Using the protocol read instead
        of a direct ``self._session._state.path`` filesystem access is what
        lets agent sessions run on sandbox backends, whose state lives in the
        workspace pod and exposes no local ``.path`` (see FINDINGS F-K8S-AGENT).
        """
        return f"sessions/{self._session.session_id}/messages.jsonl"

    async def _read_messages_jsonl(self) -> list[Message]:
        """Rebuild the LLM history, honoring the last compaction marker.

        messages.jsonl is shared between the LLM conversation history
        (role/parts Messages, written by AgentSession + ``_persist_turn``) and
        the session event log (seq/kind/ts SessionMessageRecords, written by
        the dispatch WorkspaceMessageWriter for WS replay). Only the
        Message-shaped lines are LLM history; the event records are skipped
        (see FINDINGS F10b). When a ``compaction_marker`` record is present,
        every Message line physically at/before the LAST marker is folded into
        one synthetic assistant summary (see
        :func:`reconstruct_compacted_history`).
        """
        # The session's cached view of the log (Task 14, stage 1): one read, only the lines appended since the last read are parsed, and the
        # decode and parse run off the loop.
        return (await self._log_view()).history

    async def _last_compaction(self) -> tuple[int | None, tuple[str, str] | None]:
        """``(tokens_after, noted)`` of the newest compaction: what the window's snapshot read already said when the
        invoke has just opened it (consumed once), else read from ``messages.jsonl``."""
        cached, self._window_last_compaction = self._window_last_compaction, None
        if cached is not None:
            return cached
        state = (await self._log_view()).compaction
        return state.tokens_after, state.noted

    async def _read_messages_jsonl_text(self) -> str:
        """The whole log as text (every segment)."""
        from primer.workspace.segments import SessionLog, StateRepoSource

        raw = await SessionLog(StateRepoSource(self._session._state), f"sessions/{self._session.session_id}").read_all()
        return raw.decode("utf-8") if raw else ""

    async def _rewrite_log(self, *, summary: str, op: str, new_lines: bytes) -> None:
        """Write the log whole (a repo that cannot append, or the flag off): the active segment as read under the messages lock, plus ``new_lines``;
        the repo rotates to the next segment when the active one is full (see :class:`primer.int.state_repo.LogRewrite`)."""
        from primer.int.state_repo import LogRewrite
        from primer.workspace.segments import read_active_segment

        name, existing = await read_active_segment(self._session._state, self._session.session_id)
        if existing and not existing.endswith(b"\n"):
            existing += b"\n"
        await self._session.commit_state(summary=summary, op=op, log_rewrite=LogRewrite(name, existing, new_lines))  # type: ignore[arg-type]

    async def _fetch_last_assistant_text(self) -> str | None:
        """Return the text of the most recent assistant message, or None.

        The turn that just ended persisted it, so it is taken from there; the history is read only when the
        invoke persisted no assistant message of its own."""
        newest = self._persisted_assistant
        msgs = [newest] if newest is not None else await self._read_messages_jsonl()
        for msg in reversed(msgs):
            if msg.role == "assistant":
                texts: list[str] = []
                for part in msg.parts:
                    if part.type == "text":
                        texts.append(part.text)  # type: ignore[union-attr]
                return "".join(texts) if texts else None
        return None


def _max_event_log_seq(text: str) -> int:
    """Return the highest ``seq`` among event-log records in ``text``, else 0.

    Only :class:`SessionMessageRecord` lines carry a ``seq`` (the interleaved
    role/parts Message lines are seqless). Used to give an appended compaction
    marker a strictly-greater monotonic seq than every prior event-log record.
    """
    max_seq = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(obj, dict)
            and "kind" in obj
            and isinstance(obj.get("seq"), int)
            and obj["seq"] > max_seq
        ):
            max_seq = obj["seq"]
    return max_seq


def _ends_with_question(text: str) -> bool:
    """Crude heuristic: does the trimmed text end with a question mark?"""
    stripped = text.rstrip()
    return stripped.endswith("?")


def _extract_question(text: str) -> str:
    """Return the trimmed text up to and including the trailing question mark."""
    return text.rstrip()


_SUMMARY_MAX_CHARS = 72


def _summary_excerpt_from_messages(messages: "list[Message]") -> str | None:
    """Build a single-line excerpt from the turn's assistant text + any
    tool-call surface, so the commit subject in ``git log`` is actually
    informative.

    Picks the LAST assistant message in ``messages`` and joins any text
    parts; trims to ``_SUMMARY_MAX_CHARS`` characters with an ellipsis.
    Falls back to listing the tool names called when there's no text
    (pure tool-use turn). Returns ``None`` when neither is available.
    """
    last_assistant = None
    for m in messages:
        if getattr(m, "role", None) == "assistant":
            last_assistant = m
    if last_assistant is None:
        return None

    text_parts: list[str] = []
    tool_names: list[str] = []
    for part in last_assistant.parts:
        t = getattr(part, "type", None) or part.__class__.__name__.lower()
        text = getattr(part, "text", None)
        if isinstance(text, str) and text.strip():
            text_parts.append(text.strip())
        # ToolCallPart-shaped: surface the tool name when there's no text.
        tool_name = getattr(part, "tool_name", None) or getattr(part, "name", None)
        if tool_name and "tool" in (t or "").lower():
            tool_names.append(str(tool_name))

    summary: str
    if text_parts:
        summary = " ".join(text_parts).replace("\n", " ").strip()
    elif tool_names:
        summary = "tool_use: " + ", ".join(tool_names)
    else:
        return None

    summary = " ".join(summary.split())
    if len(summary) > _SUMMARY_MAX_CHARS:
        summary = summary[: _SUMMARY_MAX_CHARS - 1].rstrip() + "…"
    return summary


__all__ = ["WorkspaceAgentExecutor"]
