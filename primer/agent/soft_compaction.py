"""The soft-compaction guard and the context-edit seam (compaction controls, task 3).

For an agent with ``soft_compaction`` on, the executors install
:class:`SoftCompactionGuard` (as the :class:`primer.agent.loop.PromptGuard`
and/or alongside a ``ReplayGuard`` through :func:`compose_guards`) and set
the turn's tool manager's ``context_edit_handler`` to it. Before every model
call the guard rebuilds the anchored view of the history (system messages
unanchored, the history with its anchors, the current turn ``None``), applies
the recorded edits, renders the anchors, estimates the outgoing prompt with
the hard trigger's own estimators, and appends the warning note while the
estimate is at or above the agent's soft trigger and below the hard trigger.
The anchors and the two tool definitions ride on EVERY call; only the note
comes and goes, and nothing it adds is stored.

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

    ``hard_pct`` (the hard trigger as a percentage of the usable context)
    leaves the automatic-compaction sentence out when it is ``None`` (graph
    agent nodes and subagent runs have no automatic compaction). ``largest``
    is the up-to-10 list of the view's largest anchored messages, largest
    first.
    """
    lines = [f"Your context is about {pct}% full ({used} of {usable} tokens)."]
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
    """

    def __init__(
        self,
        *,
        agent: Agent,
        usable_tokens: int,
        system_count: int,
        history: list[AnchoredMessage],
        edits: list[HistoryEdit],
        persist: Callable[[HistoryEdit, int, int], Awaitable[HistoryEdit]],
        hard_pct: int | None,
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

    async def before_call(self, prompt: list[Message], *, tools: list[Tool]) -> list[Message]:
        sc = self._system_count
        system = prompt[:sc]
        rest = prompt[sc + len(self._history) :]
        view: list[AnchoredMessage] = [AnchoredMessage(None, m) for m in system]
        view.extend(self._history)
        view.extend(AnchoredMessage(None, m) for m in rest)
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
        estimate and the one the plan would leave -- so the record it stores
        carries them as the session's history-edited event. A replace's summary
        is not anchored yet (the store fills ``summary_anchor`` from the log),
        so the after figure misses its few anchor-prefix tokens."""
        before = self._last_estimate or 0
        rendered = render_anchors(apply_edits(self._view, [plan]))
        after = self._estimate(rendered[self._system_count :], rendered[: self._system_count], self._last_tools)
        saved = await self._persist(plan, before, after)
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
        self._check_ids(ids)
        plan = plan_delete(self._require_view(), ids)
        _, before, after = await self._commit(plan)
        anchors = ", ".join(f"#{anchor}" for anchor in plan.anchors)
        return f"deleted {anchors}; ~{before:,} -> ~{after:,} tokens"

    async def replace(self, first: int, last: int, text: str) -> str:
        plan = plan_replace(self._require_view(), first, last, text)
        saved, before, after = await self._commit(plan)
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


class _SoftTurnCapture:
    """The prompt-side bookkeeping of one run turn's soft layer.

    Composed BEFORE the soft guard, so every outgoing prompt is snapshotted
    (the loop appends to the SAME list between calls) and the soft guard's
    base estimate for that call is re-derived over the same view with the
    hard trigger's own estimators - the turn's ``persist`` callback then
    reports each edit's tokens before/after the guard's own way (the answer
    line's figures) without reaching into the guard.
    """

    def __init__(
        self,
        *,
        system_count: int,
        anchored: list[AnchoredMessage],
        edits: list[HistoryEdit],
    ) -> None:
        self._sc = system_count
        self._anchored = anchored
        self._edits = edits
        self.prompt: list[Message] = []
        self.last_tools: list[Tool] = []
        self.last_estimate: int | None = None

    def _view(self, prompt: list[Message]) -> list[AnchoredMessage]:
        return (
            [AnchoredMessage(None, m) for m in prompt[: self._sc]]
            + self._anchored
            + [AnchoredMessage(None, m) for m in prompt[self._sc + len(self._anchored) :]]
        )

    def estimate(
        self, prompt: list[Message], edits: list[HistoryEdit], tools: list[Tool]
    ) -> int:
        rendered = render_anchors(apply_edits(self._view(prompt), edits))
        return (
            CompactionStrategy._estimate_tokens(rendered[self._sc :])
            + CompactionStrategy.estimate_fixed_overhead(rendered[: self._sc], tools)
        )

    async def before_call(
        self, prompt: list[Message], *, tools: list[Tool]
    ) -> list[Message]:
        self.prompt = list(prompt)
        self.last_tools = list(tools)
        self.last_estimate = self.estimate(prompt, self._edits, tools)
        return prompt

    def after_call(self, usage) -> None:
        return None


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
    persisted before the turn (the current turn's messages are not written
    yet, so they take no anchor, spec section 4.3). ``turn_edits`` starts as
    the run's stored edits; the guard appends the turn's own (it appends
    whatever ``persist`` returns), so ``turn_edits[len(stored_edits):]``
    are the new ones to save with the turn (or to hand to the next park).
    ``persist`` fills the run fields the store leaves to it: ``after_messages``
    is the anchored region's size at turn start, and a replace's
    ``summary_anchor`` counts the earlier summaries before or at the same
    position, creation order (the turn's own, through the live list). The
    callback takes the guard's measured ``tokens_before`` / ``tokens_after``
    (task 4's persist signature) for the event's figures; when the guard
    hands in none (this branch's own guard, pre-merge), the capture guard's
    re-derivation of the same figures stands in. Every edit emits the
    run's ``run.history_edited`` event with its op, count and those token
    figures, the way the session's ``session.history_edited`` does. A run
    turn has no automatic compaction, so the note leaves the hard-trigger
    sentence out (``hard_pct=None``).
    """
    turn_edits: list[HistoryEdit] = [edit_from_dict(d) for d in stored_edits]
    capture = _SoftTurnCapture(system_count=system_count, anchored=anchored, edits=turn_edits)

    async def persist(
        plan: HistoryEdit,
        tokens_before: int | None = None,
        tokens_after: int | None = None,
    ) -> HistoryEdit:
        k = len(anchored)
        if plan.op == "replace":
            positions = [
                e.after_messages
                for e in turn_edits
                if e.op == "replace" and e.after_messages is not None
            ]
            saved = HistoryEdit(
                op="replace",
                anchors=plan.anchors,
                text=plan.text,
                summary_anchor=(
                    k
                    + sum(1 for q in positions if q < k)
                    + sum(1 for q in positions if q == k)
                ),
                after_messages=k,
            )
        else:
            saved = HistoryEdit(
                op="delete", anchors=plan.anchors, text=None, after_messages=k
            )
        if recorder is not None:
            # The guard hands in its own before/after figures (task 4's
            # persist signature, feat/compaction-controls); until that guard
            # lands on this branch the capture guard's re-derivation stands
            # in, so the event carries the same numbers either way.
            await recorder.emit(
                "run.history_edited",
                session_id=session_id,
                workspace_id=workspace_id,
                payload={
                    "op": saved.op,
                    "count": len(saved.anchors),
                    "tokens_before": (
                        tokens_before
                        if tokens_before is not None
                        else (capture.last_estimate or 0)
                    ),
                    "tokens_after": (
                        tokens_after
                        if tokens_after is not None
                        else capture.estimate(
                            capture.prompt, [*turn_edits, saved], capture.last_tools
                        )
                    ),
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
    )
    return compose_guards(capture, guard), guard, turn_edits


__all__ = [
    "ContextEditHandler",
    "SoftCompactionGuard",
    "anchor_stream",
    "build_soft_turn",
    "compose_guards",
    "soft_note",
]
