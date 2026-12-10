"""The soft-compaction guard and the context-edit seam (compaction controls, task 3).

For an agent with ``soft_compaction`` on, the executors install
:class:`SoftCompactionGuard` (as the :class:`primer.agent.loop.PromptGuard`
and/or alongside a ``ReplayGuard`` through :func:`compose_guards`) and set
the turn's tool manager's ``context_edit_handler`` to it. Before every model
call the guard rebuilds the anchored view of the history (system messages
unanchored, the persisted history with its anchors, and the current turn's
messages anchored too, from the first call they appear in, continuing the
stream from ``next_anchor``), applies the recorded edits, renders the
anchors, estimates the outgoing prompt with the hard trigger's own
estimators, and appends the warning note while the estimate is at or above
the agent's soft trigger and below the hard trigger - and while no context
edit of the turn has yet freed nothing: once an edit is refused (or leaves
the estimate no lower than before it) the note stops for the rest of the
turn, and the next turn's fresh guard starts armed again. The anchors and the two
tool definitions ride on EVERY call; only the note comes and goes, and
nothing it adds is stored.

The guard also answers the ``ctx__delete`` and ``ctx__replace`` calls through
its :class:`ContextEditHandler` face: a successful plan is persisted through
the executor-supplied callback (which receives the measured tokens before and
after, stores the edit -- the record's payload carries the figures -- and
returns it with ``summary_anchor`` -- and ``after_messages`` on runs --
filled in), appended to the turn's edits, and answered in one short line.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from primer.agent.compaction import CompactionStrategy, effective_budget
from primer.agent.context_edits import (
    AnchoredMessage,
    ContextEditError,
    HistoryEdit,
    apply_edits,
    edit_from_dict,
    largest,
    plan_delete,
    plan_replace,
    render_anchors,
)
from primer.agent.tool_listing import with_trailing_notice
from primer.model.agent import Agent
from primer.model.chat import Message, TextPart, Tool
from primer.observability.metrics import compaction_soft_edits_total, compaction_soft_note_total

if TYPE_CHECKING:
    from primer.agent.loop import PromptGuard
    from primer.model_profile import ResolvedModel


@runtime_checkable
class ContextEditHandler(Protocol):
    """Answers one ``ctx__`` tool call; the soft layer is the implementation.

    Both methods return the one-line answer the tool call gets and raise
    :class:`primer.agent.context_edits.ContextEditError` (kind ``not-found``,
    ``bad-request`` or ``validation-error``) for a refused edit, which the
    tool manager turns into a tool error of the same kind.
    """

    async def delete(self, ids: list[int]) -> str: ...

    async def replace(self, first: int, last: int, text: str) -> str: ...


SOFT_NOTE_MARKER = (
    "This note is from the runtime, not the user: it is not a request to reply to."
)

SOFT_NOTE_CARRY_ON = (
    "Carry on with the task you were working on, after freeing context if you choose to."
)


def soft_note(
    *,
    pct: int,
    used: int,
    usable: int,
    hard_pct: int | None,
    largest: list[tuple[int, int, str]],
    compaction_prompt: str | None,
) -> str:
    """The warning note (spec section 4.4): appended at the END of the outgoing prompt.

    It opens with :data:`SOFT_NOTE_MARKER` and ends with
    :data:`SOFT_NOTE_CARRY_ON`: the note rides the prompt as the LAST message
    (as a user message, where a model reads the current request), so it must
    read as the runtime's and never as the user's request - a weaker model
    answering the note instead of the task is the failure the marker and the
    carry-on line exist to rule out.

    ``hard_pct`` (the hard trigger as a percentage of the usable context)
    leaves the automatic-compaction sentence out when it is ``None`` (graph
    agent nodes and subagent runs have no automatic compaction). ``largest``
    is the up-to-10 list of the view's largest anchored messages, largest
    first.
    """
    lines = [
        SOFT_NOTE_MARKER,
        f"Your context is about {pct}% full ({used} of {usable} tokens).",
    ]
    if hard_pct is not None:
        lines.append(f"Automatic compaction will summarise your older history at {hard_pct}%.")
    lines.append(
        "Free context now with `ctx__delete` and `ctx__replace`: drop what you no "
        "longer need, and replace long stretches with a short text that keeps the "
        "facts, decisions and open items your task still needs."
    )
    if largest:
        lines.append(
            "Largest messages: "
            + "; ".join(f"#{anchor} {tokens} tokens ({label})" for anchor, tokens, label in largest)
        )
    if compaction_prompt:
        lines.append(compaction_prompt)
    lines.append(SOFT_NOTE_CARRY_ON)
    return "\n".join(lines)


class SoftCompactionGuard:
    """The :class:`primer.agent.loop.PromptGuard` of an agent with soft compaction on.

    Constructed per turn by the executors (task 4) with the turn's anchored
    history, the model's usable context (``effective_budget``), how many of
    the prompt's leading messages are system messages, the hard trigger as a
    percentage (``None`` on runs without automatic compaction) and the
    executor's ``persist`` callback. The guard keeps the turn's recorded
    edits in the list it was given (a successful edit appends the persisted
    one) and answers the ``ctx__`` tools against its newest view.

    ``next_anchor`` is the anchor stream's next number at the turn's start
    (the length of the stream the anchored history holds): the current
    turn's messages are anchored too, from the first call they appear in
    (spec section 4.3), continuing the stream -- the turn's first new
    message is #next_anchor, the next #next_anchor+1, and a replace summary
    made during the turn takes the next number when it is made, so later
    messages continue after it. A number, once shown, never changes within
    the turn: the loop only appends to the prompt, so the turn's messages
    keep their identity across calls and the guard numbers the new tail.

    Once a context edit of the turn frees nothing (it is refused, or the
    estimate after it is not lower than before it), the guard stops adding
    the note for the rest of the turn: the loop re-prompts after a refused
    dispatch, so without it a model that repeats a failing edit is nagged
    on every round it burns, and nothing the note says would change the
    outcome. A successful edit that frees context keeps the note's normal
    behaviour. The flag is per-turn (the guard is constructed per turn), so
    the next turn starts armed again; nothing it does ends the turn (no
    breaker, no cap).
    """

    def __init__(
        self,
        *,
        agent: Agent,
        usable_tokens: int,
        system_count: int,
        history: list[AnchoredMessage],
        edits: list[HistoryEdit],
        persist: Callable[..., Awaitable[HistoryEdit]],
        hard_pct: int | None,
        next_anchor: int,
        turn_message_count: list[int] | None = None,
        occupied: frozenset[int] = frozenset(),
    ) -> None:
        if agent.soft_compaction is None:
            raise ValueError("SoftCompactionGuard needs an agent with soft_compaction set")
        self._agent = agent
        self._trigger_ratio = agent.soft_compaction.trigger_ratio
        self._usable = usable_tokens
        self._system_count = system_count
        self._history = history
        self._edits = edits
        self._persist = persist
        self._hard_pct = hard_pct
        self._hard_tokens = (
            int(usable_tokens * hard_pct / 100) if hard_pct is not None else None
        )
        self._compaction_prompt = "\n\n".join(agent.compaction_prompt) or None
        self._view: list[AnchoredMessage] | None = None
        self._last_estimate: int | None = None
        self._last_system: list[Message] = []
        self._last_tools: list[Tool] = []
        # The current turn's numbered messages (in order, including ones an
        # edit has hidden from the view: they stay in the raw prompt) and the
        # next number to assign (a replace summary made this turn takes one
        # too, at the moment it is made).
        self._turn_numbered: list[AnchoredMessage] = []
        self._turn_counter = next_anchor
        # Stream slots the stored edits stand up OUTSIDE the anchored region
        # (a run that parked: the turn's own messages the summary counted when
        # it was made were not persisted, so the summary's slot sits past the
        # region the resume's guard is built from). The counter jumps over
        # them, so the resume's numbers are the ones the parked turn showed
        # (spec section 4.8).
        self._occupied: frozenset[int] = frozenset(occupied)
        # Runs (build_soft_turn) pass a shared cell to read the turn's
        # message count when they fill a replace's ``after_messages``.
        self._turn_message_count = turn_message_count
        # The note has stopped for this turn: a context edit the turn made
        # freed nothing (it was refused, or the estimate after it is not
        # lower than before it), so the note would only nag again for an
        # edit the turn has already shown does not free context. Fresh per
        # turn (the guard is constructed per turn), so the next turn starts
        # armed again (the unbounded-loop finding, owner ruling: stop the
        # nagging; nothing ends the turn).
        self._note_silenced = False
        # The stream's anchor floor a mid-turn overflow rebase moved the counter onto (the
        # marker's kept tail continues at its true log anchors, the turn's new messages
        # continue past them): records made after the rebase are already in the log's
        # anchor coordinates, so the writer translates only lines the marker's fold does
        # not count (review G1). None when the turn never rebased.
        self._rebase_point: int | None = None

    @property
    def rebase_point(self) -> int | None:
        """The anchor floor :meth:`rebase_on_compaction` moved the counter onto, or ``None``
        when the turn never rebased (the writer then translates from the turn's start)."""
        return self._rebase_point

    def _next_number(self) -> int:
        """The stream's next free number: past the region's length and past
        every slot a stored summary occupies outside the region."""
        while self._turn_counter in self._occupied:
            self._turn_counter += 1
        return self._turn_counter

    # ---- PromptGuard -----------------------------------------------------------

    def _estimate(self, non_system: list[Message], system: list[Message], tools: list[Tool]) -> int:
        """The outgoing prompt's size, over the hard trigger's population: the
        non-system messages at the per-part heuristic and the fixed part
        (the system messages and the tool schemas) at
        :meth:`CompactionStrategy.estimate_fixed_overhead`, so the soft and
        hard comparisons agree."""
        return (
            CompactionStrategy._estimate_tokens(non_system)
            + CompactionStrategy.estimate_fixed_overhead(system, tools)
        )

    def _number_turn(self, rest: list[Message]) -> None:
        """Give the current turn's messages their numbers (spec section 4.3).

        The loop only appends to the prompt, so the messages already numbered
        are a prefix of ``rest`` and keep their numbers; each message in the
        new tail takes the next free number. A replace summary made this turn
        took a number at the moment it was made, so the tail continues after it.
        """
        for m in rest[len(self._turn_numbered) :]:
            num = self._next_number()
            self._turn_numbered.append(AnchoredMessage(num, m))
            self._turn_counter = num + 1
        if self._turn_message_count is not None:
            self._turn_message_count[0] = len(self._turn_numbered)

    @property
    def turn_message_numbers(self) -> list[int]:
        """The numbers the current turn's messages take in the anchor stream, in order (the writer that
        interleaves the turn's edit records with its messages reads them, spec section 4.6)."""
        return [am.anchor for am in self._turn_numbered]

    @property
    def turn_user_run(self) -> int:
        """The count of the leading user messages among the current turn's live messages (0 when the turn
        has no user run of its own). The marker's writer splits the kept tail's anchors on it: a tail trim
        that summarises the turn's earlier rounds keeps the turn's user run as the kept tail's head, and the
        user run's anchors are the turn's FIRST live numbers only when the turn opened with it."""
        count = 0
        for am in self._turn_numbered:
            if am.message.role != "user":
                break
            count += 1
        return count

    async def before_call(self, prompt: list[Message], *, tools: list[Tool]) -> list[Message]:
        sc = self._system_count
        system = prompt[:sc]
        rest = prompt[sc + len(self._history) :]
        self._number_turn(rest)
        view: list[AnchoredMessage] = [AnchoredMessage(None, m) for m in system]
        view.extend(self._history)
        view.extend(self._turn_numbered)
        self._view = apply_edits(view, self._edits)
        rendered = render_anchors(self._view)
        estimate = self._estimate(rendered[sc:], system, tools)
        self._last_estimate = estimate
        self._last_system = list(system)
        self._last_tools = list(tools)
        soft_threshold = int(self._usable * self._trigger_ratio)
        if estimate < soft_threshold:
            return rendered
        if self._hard_tokens is not None and estimate >= self._hard_tokens:
            # At or above the hard trigger: today's behaviour (in a workspace
            # session the automatic compaction handles it); no note.
            return rendered
        if self._note_silenced:
            # A context edit this turn freed nothing (a refusal, or the
            # estimate after it not lower than before it): the note stops for
            # the rest of the turn.
            return rendered
        note = soft_note(
            pct=int(round(estimate * 100 / self._usable)) if self._usable else 100,
            used=estimate,
            usable=self._usable,
            hard_pct=self._hard_pct,
            largest=largest(self._view),
            compaction_prompt=self._compaction_prompt,
        )
        note_message = Message(role="user", parts=[TextPart(text=note)])
        if self._hard_tokens is not None and (
            estimate + CompactionStrategy._estimate_tokens([note_message]) >= self._hard_tokens
        ):
            # The note itself would reach the hard trigger: the call is treated
            # as at or above hard instead, so the note never pushes a call over.
            return rendered
        compaction_soft_note_total.inc()
        return with_trailing_notice(rendered, note)

    def after_call(self, usage) -> None:
        return None

    def rebase_on_compaction(self, anchored: "list[AnchoredMessage]") -> None:
        """The overflow recovery replaced the head (review F3): the turn's history is now the
        compacted one (the summary and the kept tail), so the view follows it instead of the
        pre-compaction history it was built from. The turn's already-run rounds stand in the
        compacted tail under the marker's anchors; the turn's NEW messages continue the stream
        past the compacted region, and no number the region uses is handed out again."""
        self._history = anchored
        self._turn_numbered = []
        used = [am.anchor for am in anchored if am.anchor is not None]
        self._turn_counter = max(used, default=-1) + 1
        self._rebase_point = self._turn_counter
        self._occupied = frozenset()
        self._view = None
        self._last_estimate = None
        if self._turn_message_count is not None:
            self._turn_message_count[0] = 0

    # ---- ContextEditHandler ------------------------------------------------------

    def _require_view(self) -> list[AnchoredMessage]:
        if self._view is None:
            # A tool call only ever arrives after a model call, which always
            # ran before_call; this is a defensive refusal, not a reachable one.
            raise ContextEditError("bad-request", "no model call has been made yet to edit")
        return self._view

    async def _commit(self, plan: HistoryEdit) -> tuple[HistoryEdit, int, int]:
        """Persist the planned edit, apply it to the newest view and measure
        what the next call's prompt will weigh (without the note).

        The persist callback receives the measured figures -- the last
        estimate and the one the plan would leave -- and the number the edit
        takes in the turn's stream at the moment it is made (a replace's
        summary anchor; a delete's record position, where its line sits in the
        turn's commit), so the record it stores carries them. For a session the
        writer holds the record until the turn's messages are written (spec
        section 4.6); for a run it fills the run fields. The next free number a
        replace consumes is spent here, so the turn's later messages continue
        after the summary."""
        before = self._last_estimate or 0
        rendered = render_anchors(apply_edits(self._view, [plan]))
        after = self._estimate(rendered[self._system_count :], rendered[: self._system_count], self._last_tools)
        # A replace stands a summary up: it takes the next FREE number (a
        # stored summary outside the region holds a slot the counter has to
        # jump over, spec section 4.8); a delete takes no slot of its own, so
        # its record position is the counter as it stands.
        placed_at = self._next_number() if plan.op == "replace" else self._turn_counter
        saved = await self._persist(plan, before, after, placed_at)
        if saved.op == "replace":
            self._turn_counter = placed_at + 1
        self._edits.append(saved)
        compaction_soft_edits_total.labels(op=saved.op).inc()
        self._view = apply_edits(self._view, [saved])
        return saved, before, after

    def _check_ids(self, ids: list[int]) -> None:
        """The argument rules the minimal tool schema leaves to the handler (compaction
        controls): at least one id, unique, each >= 0 -- refused as ``validation-error``
        like schema failures, so the answer is the same kind either way."""
        if not ids:
            raise ContextEditError("validation-error", "ids must name at least one message")
        seen: set[int] = set()
        duplicates: set[int] = set()
        for value in ids:
            if value in seen:
                duplicates.add(value)
            seen.add(value)
        if duplicates:
            raise ContextEditError(
                "validation-error", f"ids must be unique: {', '.join(str(a) for a in sorted(duplicates))}"
            )
        negatives = sorted({value for value in ids if value < 0})
        if negatives:
            raise ContextEditError(
                "validation-error", f"ids must be >= 0: {', '.join(str(a) for a in negatives)}"
            )

    async def delete(self, ids: list[int]) -> str:
        try:
            self._check_ids(ids)
            plan = plan_delete(self._require_view(), ids)
            _, before, after = await self._commit(plan)
        except ContextEditError:
            # Refused: it frees nothing, so the note stops for the rest of the turn.
            self._note_silenced = True
            raise
        if after >= before:
            # The edit left the estimate no lower than before it: the note stops too.
            self._note_silenced = True
        anchors = ", ".join(f"#{anchor}" for anchor in plan.anchors)
        return f"deleted {anchors}; ~{before:,} -> ~{after:,} tokens"

    async def replace(self, first: int, last: int, text: str) -> str:
        try:
            plan = plan_replace(self._require_view(), first, last, text)
            saved, before, after = await self._commit(plan)
        except ContextEditError:
            # Refused: it frees nothing, so the note stops for the rest of the turn.
            self._note_silenced = True
            raise
        if after >= before:
            # The edit left the estimate no lower than before it: the note stops too.
            self._note_silenced = True
        return (
            f"replaced #{plan.anchors[0]}..#{plan.anchors[-1]} with #{saved.summary_anchor}; "
            f"~{before:,} -> ~{after:,} tokens"
        )


class _ComposedGuard:
    """Several guards at one seam: ``before_call`` runs in order (each sees the
    previous one's output), ``after_call`` runs on all of them."""

    def __init__(self, guards: tuple) -> None:
        self._guards = guards

    async def before_call(self, prompt: list[Message], *, tools: list[Tool]) -> list[Message]:
        out = prompt
        for guard in self._guards:
            out = await guard.before_call(out, tools=tools)
        return out

    def after_call(self, usage) -> None:
        for guard in self._guards:
            guard.after_call(usage)


def compose_guards(*guards) -> "PromptGuard":
    """The guards as one :class:`primer.agent.loop.PromptGuard`: the
    soft-compaction guard composes with the post-overflow ``ReplayGuard`` on
    the overflow replay instead of replacing it (spec section 4.7)."""
    return _ComposedGuard(guards)


# ---- Run-turn wiring (compaction controls, task 5) --------------------------


def anchor_stream(
    history: Sequence[Message], stored_edits: Sequence[dict[str, Any]]
) -> list[int]:
    """The anchor stream over a persisted history.

    Message ``i`` takes ``i`` plus the number of replace summaries the stored
    edits place at or before it (a replace sits after its ``after_messages``
    messages, at or before which the summary occupies the next anchor; a
    delete hides messages but stands up nothing new). Anchors never change
    once given, so the same stored history + edits always give the same
    anchors, and a message keeps its anchor across later turns and edits.
    """
    positions = [
        e["after_messages"]
        for e in stored_edits
        if e.get("op") == "replace" and e.get("after_messages") is not None
    ]
    return [i + sum(1 for k in positions if k <= i) for i in range(len(history))]


def build_soft_turn(
    *,
    agent: Agent,
    llm_model: "ResolvedModel",
    system_count: int,
    anchored: list[AnchoredMessage],
    stored_edits: Sequence[dict[str, Any]],
    tools: list[Tool],
    recorder: Any | None,
    session_id: str | None,
    workspace_id: str | None,
) -> tuple["PromptGuard", SoftCompactionGuard, list[HistoryEdit]]:
    """The soft layer of one RUN turn (graph agent node or subagent run):
    the composed budget, the guard (the ``context_edit_handler`` face) and
    the live edits list.

    ``anchored`` is the anchored region at turn start - the history ALREADY
    persisted before the turn. The current turn's messages are anchored too,
    from the first call they appear in, continuing the stream (spec section
    4.3); a run has no other writer, so the numbers are final. The stream the
    guard continues holds the region's slots plus the stored summaries that
    sit at or inside the region (one after its ``after_messages``-th message
    occupies a slot the region's anchor stream already counts when that
    number is at or below the region's size). A stored summary PAST the
    region -- one made when the turn's own messages were counted, as when a
    parked node's resume re-renders its input -- stands up a slot the turn's
    numbers jump over, so they are the same after a park and resume (spec
    section 4.8). ``turn_edits`` starts as the run's stored edits; the guard
    appends the turn's own (it appends whatever ``persist`` returns), so
    ``turn_edits[len(stored_edits):]`` are the new ones to save with the
    turn (or to hand to the next park). ``persist`` fills the run fields the
    store leaves to it: a replace's ``summary_anchor`` is the guard's number
    (the turn's next number at the moment it is made), and ``after_messages``
    is the number of the run's messages before the summary when it was made
    (the region plus the turn's messages so far), so ``anchor_stream`` over
    the saved prompt and edits gives back every number the turn showed, after
    a park and resume too. The callback takes the guard's measured
    ``tokens_before`` / ``tokens_after`` for the event's figures, the way the
    session's ``session.history_edited`` record carries its. Every edit emits
    the run's ``run.history_edited`` event with its op, count and those token
    figures. A run turn has no automatic compaction, so the note leaves the
    hard-trigger sentence out (``hard_pct=None``).
    """
    turn_edits: list[HistoryEdit] = [edit_from_dict(d) for d in stored_edits]
    # The stream the guard continues: the region's slots plus the stored
    # summaries at or inside the region. A stored summary past it (a parked
    # turn's own messages are not the region's) is a slot to jump over.
    n = len(anchored)
    next_anchor = n + sum(
        1
        for d in stored_edits
        if d.get("op") == "replace" and d.get("after_messages") is not None and d["after_messages"] <= n
    )
    occupied = frozenset(
        d["summary_anchor"]
        for d in stored_edits
        if (
            d.get("op") == "replace"
            and d.get("after_messages") is not None
            and d["after_messages"] > n
            and isinstance(d.get("summary_anchor"), int)
            and not isinstance(d.get("summary_anchor"), bool)
        )
    )
    # The guard updates this cell with the turn's numbered-message count;
    # ``persist`` reads it to fill a replace's ``after_messages``.
    turn_messages_count = [0]

    async def persist(
        plan: HistoryEdit, tokens_before: int, tokens_after: int, placed_at: int
    ) -> HistoryEdit:
        # The run's messages before the summary when it was made: the region
        # plus the turn's own messages numbered so far.
        after_messages = len(anchored) + turn_messages_count[0]
        if plan.op == "replace":
            saved = HistoryEdit(
                op="replace",
                anchors=plan.anchors,
                text=plan.text,
                summary_anchor=placed_at,
                after_messages=after_messages,
            )
        else:
            saved = HistoryEdit(
                op="delete", anchors=plan.anchors, text=None, after_messages=after_messages
            )
        if recorder is not None:
            await recorder.emit(
                "run.history_edited",
                session_id=session_id,
                workspace_id=workspace_id,
                payload={
                    "op": saved.op,
                    "count": len(saved.anchors),
                    "tokens_before": tokens_before,
                    "tokens_after": tokens_after,
                },
            )
        return saved

    guard = SoftCompactionGuard(
        agent=agent,
        usable_tokens=effective_budget(
            llm_model.context_length, CompactionStrategy.DEFAULT_RESERVED_OUTPUT
        ),
        system_count=system_count,
        history=anchored,
        edits=turn_edits,
        persist=persist,
        hard_pct=None,  # a run has no automatic compaction
        next_anchor=next_anchor,
        # The guard reports the turn's numbered-message count here so
        # ``persist`` can fill an edit's ``after_messages`` (the run's
        # messages before it when it was made).
        turn_message_count=turn_messages_count,
    )
    # The guard is the run's PromptGuard (the capture guard that once stood
    # in for its token figures is gone: the guard hands its figures into
    # ``persist`` now).
    return guard, guard, turn_edits


__all__ = [
    "ContextEditHandler",
    "SOFT_NOTE_CARRY_ON",
    "SOFT_NOTE_MARKER",
    "SoftCompactionGuard",
    "anchor_stream",
    "build_soft_turn",
    "compose_guards",
    "soft_note",
]
