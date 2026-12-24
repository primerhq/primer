"""Shared single-turn agent loop.

Extracts the inner LLM + tool-dispatch loop from
:class:`_BaseAgentExecutor` so both the agent executor (chat /
workspace) and the graph executor (per-node invocation) share the
same logic. Keeps the project's agent-loop semantics consistent
no matter which entry point invoked the agent.

Behaviour:

* Calls ``llm.stream(...)`` with the supplied prompt, ``response_format``,
  the tool catalogue from the supplied :class:`ToolExecutionManager`, and
  the resolved profile's config (reasoning, extended) translated for the
  adapter's wire.
  Toolsets the manager left out of the turn (an MCP toolset that could not
  list its tools) are named, with the reason, in a notice added to the system
  message of the prompt that is SENT; the notice is never kept or persisted.
* Yields every event live (no buffering at this layer).
* When the assistant emits :class:`ToolCallPart`s, dispatches each via
  the manager, synthesises an :class:`ExtendedEvent(_ExecutorToolResult)`
  for taps, and re-arms the LLM call with the tool-result messages
  appended.
* Loops until the assistant produces a non-tool stop OR the LLM stream
  yields no convertible events (empty / error stream).
* Writes the assistant + tool-result messages into the caller-provided
  ``messages_out`` list (mutated in place).
* A call that asks to park (``YieldToWorker``) leaves in the middle of its
  round: the client actions and results of the calls that finished before it
  are yielded first (as a finished batch yields them), the park exception
  carries those results and the calls after it (``completed_results``,
  ``remaining_calls``), and the round is NOT appended to ``messages_out``:
  the resume answers every call of it (``primer.agent.parked_round``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol

import primer.observability.metrics as _metrics

from primer.agent.context_edits import _ANCHOR_LEADING, _ANCHOR_TRAILING, strip_anchor
from primer.agent.interrupt import Interrupted, interruptible
from primer.agent.job_plan import plan_jobs
from primer.agent.stoppable_call import run_stoppable
from primer.agent.tool_listing import unavailable_toolsets_notice, with_closing_user_notice, with_system_notice
from primer.agent.tool_manager import ToolExecutionManager
from primer.common.context_overflow import is_context_overflow_error
from primer.common.log import redact_credentials
from primer.llm._reasoning import profile_extended, profile_stream
from primer.llm._tokenizer.char_fallback import count_tokens_char_fallback
from primer.media.hydrate import hydrate_prompt_parts
from primer.model.chat import (
    Done,
    Error,
    ExtendedEvent,
    Message,
    StreamEvent,
    TextDelta,
    TextPart,
    Tool,
    ToolCallDelta,
    ToolCallEnd,
    ToolCallPart,
    ToolCallStart,
    ToolResultPart,
    TurnStreamFailure,
    TurnStreamOverflow,
    Usage,
    output_to_message,
    _ClientAction,
    _ExecutorToolResult,
    _LlmCall,
)
from primer.model.except_ import AuthRequiredError, PrimerError
from primer.model.yield_ import ToolWaitPark, YieldToWorker, asks_a_person


if TYPE_CHECKING:
    from primer.int.artifact_storage import ArtifactStorage
    from primer.int.llm import LLM
    from primer.model.agent import Agent
    from primer.model_profile import ResolvedModel


logger = logging.getLogger(__name__)

# The synthetic result a tool call gets when a Stop landed before the loop dispatched its round.
_STOPPED_REFUSAL = "not run: stopped by user"
# ... and when the round it asked for is the one that hit ``max_tool_turns``.
_TOOL_CAP_REFUSAL = "not executed: tool-turn cap reached"
# ... and when a Stop landed while the call was RUNNING and it has no result to report: it asked to park, or it was
# cancelled (or abandoned) by the Stop (slice B1). It started and never reported a result, so it cannot say "not
# run". One wording for all three. (The calls that finished before it keep their real results.)
_PARK_STOPPED_REFUSAL = "interrupted: stopped by user (the call may have run, and its result was not recorded)"
# ... and when the call's streamed argument JSON was truncated or malformed: the adapter's ``{}``
# fallback is the model's cut-off arguments, not empty arguments, so the tool is answered instead
# of run on them (finding 2.5). The model is told what happened so it resends a complete call.
_INVALID_ARGS_REFUSAL = (
    "not run: your tool call's arguments were truncated or malformed and could "
    "not be parsed as a JSON object. Send the complete arguments and retry the call."
)
# The note the model gets on the round at ``max_tool_turns - 1`` - the last round whose tool
# calls are executed (the cap round's calls are answered, not run): told the turn ends after the
# next round, it commits to an answer instead of being cut off mid-search. Neutral wording by
# design - it must read as a turn mechanic to any model, whatever the task.
TOOL_TURN_TAIL_NOTE = (
    "This is the last round on which your tool calls will be executed: tool calls requested after this round "
    "will not be executed, and the turn will end. Commit to your final answer with the evidence you have "
    "gathered so far, or make one last tool call now so you can answer on the next round."
)
# The turn-continuation notice: sent on the outgoing prompt of the model call that FOLLOWS a round
# in which the model ended the turn with a final message (no tool calls) on an autonomous turn whose
# Agent.turn_continuation_steps budget has a step left. It asks the model for the task's completion
# condition and the in-conversation evidence that it is met, before the turn may stand ended. Neutral
# wording by design, in the same class as TOOL_TURN_TAIL_NOTE: it names no tests, builds, verifiers
# or files, and it asks for evidence IN THIS CONVERSATION - so the model re-runs its own commands and
# re-reads its own outputs (the tools it already has) instead of hunting for external grading
# material.
TURN_CONTINUATION_NOTICE = (
    "Your last message would end the turn. Before it can stand, answer: what completion condition does "
    "the task you were given require? What evidence in this conversation establishes that the condition "
    "is satisfied? What work remains unfinished? If the evidence does not establish the condition, "
    "continue working with tool calls instead of ending the turn. If you have exhausted the meaningful "
    "courses of action, say so and state what you tried and why it is stuck."
)


def _arguments_invalid(call: ToolCallPart, buffered: Sequence[StreamEvent]) -> bool:
    """Whether the raw argument fragments of ``call`` fail to parse as the JSON object the
    adapter settled on (``{}``).

    A call with no fragments at all is trusted: empty arguments legitimately stream no
    fragments, and the adapter parses ``{}`` for them. A BLANK joined stream is valid in
    the same way (review 2026-11-23, 2.5 round 1): Anthropic's documented stream shape
    for a no-argument tool call is a single ``partial_json: ""`` fragment, and the
    adapters settle it on ``{}`` the same way (``raw or "{}"``, see
    :func:`primer.llm._openai_common.parse_tool_arguments`). The double-decode mirrors
    that helper so the loop agrees with what the adapter accepted (a string holding a
    JSON object decodes once more).
    """
    fragments = [
        ev.arguments_delta
        for ev in buffered
        if isinstance(ev, ToolCallDelta) and ev.id == call.id
    ]
    if not fragments:
        return False
    try:
        parsed = json.loads("".join(fragments) or "{}")
        if isinstance(parsed, str):
            parsed = json.loads(parsed)
    except (TypeError, ValueError):
        return True
    return not isinstance(parsed, dict)


def _answer_undispatched(
    tool_calls: list[ToolCallPart],
    text: str,
    messages_out: list[Message] | None,
    *,
    results: Mapping[str, ToolResultPart] | None = None,
) -> Iterator[ExtendedEvent]:
    """Answer every call of a round the loop is NOT going to run with a synthetic ERROR result.

    ``results`` gives the answer for the calls that have one of their own (a notifying call that already ran keeps
    its real result; a call that was running when a Stop ended its park says so); every other call gets ``text``.

    A tool call that no result answers leaves the persisted history invalid for the provider (Anthropic
    400s every later request, OpenAI Chat Completions rejects an assistant ``tool_calls`` no tool message
    follows), so a turn that ends without dispatching a round must still answer it. This does BOTH halves
    so a caller cannot do one and forget the other: it appends the one ``tool`` message to ``messages_out``
    (the model's history; first, before any event is yielded, so closing the generator early cannot leave
    the history unpaired) and yields an ``_ExecutorToolResult`` event per call (the durable log). Callers
    iterate it and yield what it yields: ``for ev in _answer_undispatched(...): yield ev``. An error
    result, rather than dropping the call, keeps the model told that it asked and was refused.
    """
    own = results or {}
    parts = [own.get(call.id) or ToolResultPart(id=call.id, output=text, error=True) for call in tool_calls]
    if messages_out is not None:
        messages_out.append(Message(role="tool", parts=parts))
    for part in parts:
        yield ExtendedEvent(
            extended=_ExecutorToolResult(call_id=part.id, output=part.output, error=part.error, metadata=part.metadata)
        )


def _answer_a_stopped_park(
    park: "YieldToWorker | ToolWaitPark",
    tool_calls: list[ToolCallPart],
    client_actions: "list[_ClientAction]",
    messages_out: list[Message] | None,
) -> Iterator[ExtendedEvent]:
    """Answer the round whose dispatch ended in a park that a Stop has since made pointless.

    The client actions the batch already delivered go out first (tool_call -> client_action -> tool_result, as in the
    normal path). For a ``tool_wait`` batch the notifying calls already RAN and keep their real results, and the
    claimable ones never started. For an in-process park the dispatch stamped the exception with the position of the
    call that asked to wait and the results of the calls that had finished before it
    (:func:`_dispatch_tool_calls`): those keep their REAL results, the call that asked to wait is answered "may have
    run" (it was running and may have had effects it never reported), and the calls after it never started. The
    position, not ``park.tool_call_id``, finds the yielding call: for a nested yield (invoke_agent, invoke_graph) that
    id is the INNER call's raw provider id, which restarts every stream and can equal an earlier outer id. With no
    stamp every call is answered "may have run": never "not run" for a call that might have run.
    """
    for action in client_actions:
        yield ExtendedEvent(extended=action)
    own: dict[str, ToolResultPart] = {}
    if isinstance(park, ToolWaitPark):
        own = {result.id: result for _scoped_id, result in park.notifying_results}
    else:
        index = park.batch_index
        if index is None or not 0 <= index < len(tool_calls):
            own = {call.id: ToolResultPart(id=call.id, output=_PARK_STOPPED_REFUSAL, error=True) for call in tool_calls}
        else:
            own = {part.id: part for part in park.completed_results or []}
            yielding = tool_calls[index]
            own[yielding.id] = ToolResultPart(id=yielding.id, output=_PARK_STOPPED_REFUSAL, error=True)
    yield from _answer_undispatched(tool_calls, _STOPPED_REFUSAL, messages_out, results=own)


def _report_finished_before_park(
    park: YieldToWorker, client_actions: "list[_ClientAction]",
) -> Iterator[ExtendedEvent]:
    """The events of the calls a round finished before the call that asked to park (ticket 01a15327).

    The batch reports its calls only once it has run them all, so a park in the middle of a round used to drop what had
    finished: a delivered notifying call's client action never went out and no result of an earlier call was ever
    recorded. They are reported as the park leaves, as a finished batch reports them: the client actions first, then one
    ``tool_result`` per finished call (``park.completed_results``, stamped by :func:`_dispatch_tool_calls`), in the
    round's order. Nothing is appended to ``messages_out``: the round is not answered yet, the park carries the finished
    results and the calls after the one that parked (``primer.agent.parked_round``), and the resume answers the whole
    round in one ``tool`` message.
    """
    for action in client_actions:
        yield ExtendedEvent(extended=action)
    for part in park.completed_results or []:
        yield ExtendedEvent(
            extended=_ExecutorToolResult(call_id=part.id, output=part.output, error=part.error, metadata=part.metadata)
        )


class PromptGuard(Protocol):
    """The seam through which a caller may reduce the prompt before each model call.

    ``run_agent_turn`` calls :meth:`before_call` with the accumulated prompt and
    the tool catalogue immediately before EVERY ``llm.stream`` call (the first
    one included) and sends what it returns; it calls :meth:`after_call` with the
    call's ``Usage`` (``None`` when the provider reported none) once the call has
    finished. The guard sees and returns only the OUTGOING prompt: ``messages_out``
    (what the caller persists and what a park stamps onto its exception) is never
    touched, so a reduction is ephemeral and the durable record stays raw.

    The loop owns no policy: a guard that reduces nothing is the default (no guard
    at all), and later slices supply the implementation. Keep this surface small;
    it is the one place the loop knows a guard exists.
    """

    async def before_call(
        self, prompt: list[Message], *, tools: list[Tool],
    ) -> list[Message]: ...

    def after_call(self, usage: "Usage | None") -> None: ...


class SteerSource(Protocol):
    """The seam through which a caller hands the turn loop queued messages.

    ``run_agent_turn`` calls :meth:`take` at the top of every round (the first
    one included), after the Stop and wall-clock checks and before the prompt
    is hydrated and guarded, and appends what it returns to the prompt and to
    ``messages_out``. A caller that binds no source (``take_steers=None``)
    never calls it, and the loop's behaviour is byte-identical to a loop with
    no such seam. :meth:`settle` is the caller's own hook (the source's rows
    leave the queue once the turn persists its messages); the loop does not
    call it.
    """

    async def take(self) -> list[Message]: ...

    async def settle(self) -> None: ...


# The most an anchor the model is still echoing can span (``[#<n>]`` plus
# whitespace): the stripper never holds back more of a text part than this.
_ANCHOR_SPAN_MAX = 16
# A prefix that could still grow into a leading or trailing anchor: optional
# whitespace, an optional open bracket, an optional ``#``, digits, an optional
# close bracket, optional whitespace.
_ANCHOR_PARTIAL = re.compile(r"^\s*\[?\#?\d*\]?\s*$")


class _AnchorStreamStripper:
    """Strip an echoed leading or trailing anchor from the streamed text of a soft-compaction turn.

    Per text part: while the whole text so far could still grow into a
    leading anchor it is held back, then one leading strip is applied (the
    same two strips :func:`primer.agent.context_edits.strip_anchor` applies
    to the stored message); the trailing decision holds the last few
    characters (an anchor in the making, at most :data:`_ANCHOR_SPAN_MAX`)
    until the part is done, then applies one trailing strip. An anchor in
    the middle of a reply is left alone.
    """

    def __init__(self) -> None:
        self._parts: dict[int, dict] = {}

    def feed(self, index: int, text: str) -> str | None:
        """One delta of part ``index``: the part's text to emit now (``None``
        when nothing is out yet)."""
        part = self._parts.setdefault(index, {"lead": True, "held": ""})
        combined = part["held"] + text
        if part["lead"]:
            if len(combined) <= _ANCHOR_SPAN_MAX and _ANCHOR_PARTIAL.match(combined):
                part["held"] = combined  # still could be a leading anchor
                return None
            part["lead"] = False
            part["held"] = ""
            combined = _ANCHOR_LEADING.sub("", combined, count=1)
        hold = 0
        for cut in range(min(len(combined), _ANCHOR_SPAN_MAX), 0, -1):
            if _ANCHOR_PARTIAL.match(combined[len(combined) - cut :]):
                hold = cut
                break
        part["held"] = combined[len(combined) - hold :] if hold else ""
        emitted = combined[: len(combined) - hold]
        return emitted or None

    def finalize(self) -> list[tuple[int, str]]:
        """The held tail of every open part (a trailing anchor stripped), in part-index order."""
        out: list[tuple[int, str]] = []
        for index in sorted(self._parts):
            part = self._parts[index]
            tail = part["held"]
            if not tail:
                continue
            if part["lead"]:
                # The whole part was held as a possible leading anchor.
                tail = _ANCHOR_TRAILING.sub("", _ANCHOR_LEADING.sub("", tail, count=1), count=1)
            else:
                tail = _ANCHOR_TRAILING.sub("", tail, count=1)
            if tail:
                out.append((index, tail))
        return out


def _observe_llm_call(
    llm_model: "ResolvedModel",
    t0: float,
    usage: "Usage | None",
    status: str,
) -> float:
    """Record one model call against the per-profile instruments.

    This loop is the ONE model-call seam every executor shares (the base
    agent executor, the graph agent node and the subagent runner all call
    run_agent_turn), so instrumenting here counts every call exactly once.
    Returns the elapsed seconds so the caller can reuse them.
    """
    elapsed = time.monotonic() - t0
    # llm_model.provider_id is None for an aggregated profile (01a067c4);
    # prometheus_client tolerates None (coerces to the literal string
    # "None") but that defeats the label's purpose, so fall back to the
    # profile id, same as the trace-row display consumers.
    _metrics.llm_calls_total.labels(
        llm_model.provider_id or llm_model.profile_id, llm_model.profile_id, status,
    ).inc()
    if usage is not None:
        if usage.input_tokens:
            _metrics.llm_profile_tokens_total.labels(
                llm_model.profile_id, "in",
            ).inc(usage.input_tokens)
        if usage.output_tokens:
            _metrics.llm_profile_tokens_total.labels(
                llm_model.profile_id, "out",
            ).inc(usage.output_tokens)
    return elapsed


def _observe_prompt_estimate(
    llm_model: "ResolvedModel",
    usage: "Usage | None",
    prompt: list[Message],
    tools: list["Tool"],
) -> int | None:
    """Compare the provider's count of the prompt it was sent with our heuristic estimate of it.

    Returns the estimate and records ``usage.input_tokens / estimate`` on ``llm_prompt_estimate_ratio`` for a
    call that came back with usage; returns ``None`` and records NOTHING (not a zero) for one that did not,
    and does not even pass over the prompt then. The estimate is the figure the compaction trigger computes
    (the same per-part heuristic over the system prompt, the history and the tool schemas), taken from the
    prompt as SENT: after a guard reduced it, hydrated, whatever the provider actually received. Provider
    usage is free, so this costs one local pass over the prompt and no counting; it changes no decision.
    """
    if usage is None or not usage.input_tokens:
        return None
    estimate = count_tokens_char_fallback(messages=prompt, tools=tools or None)
    if estimate <= 0:
        return None
    _metrics.llm_prompt_estimate_ratio.labels(
        llm_model.provider_id or llm_model.profile_id,
    ).observe(usage.input_tokens / estimate)
    return estimate


async def _emit_llm_called(
    tool_manager: ToolExecutionManager,
    llm_model: "ResolvedModel",
    call_usage: "Usage | None",
    elapsed: float,
    status: str,
) -> None:
    """Land one ``llm.called`` on the platform event log (when wired).

    Same seam argument as :func:`_observe_llm_call`: every executor
    shares this loop, so emitting here counts every provider call
    exactly once - nested subagents included.
    """
    recorder = getattr(tool_manager, "event_recorder", None)
    if recorder is None:
        return
    session_id, workspace_id = tool_manager.workspace_session_scope
    await recorder.emit(
        "llm.called",
        session_id=session_id,
        workspace_id=workspace_id,
        payload={
            "profile_id": llm_model.profile_id,
            "provider_id": llm_model.provider_id,
            "model": llm_model.model_name,
            "input_tokens": call_usage.input_tokens if call_usage else None,
            "output_tokens": call_usage.output_tokens if call_usage else None,
            "duration_ms": max(0, int(elapsed * 1000)),
            "status": status,
        },
    )


async def run_agent_turn(
    *,
    agent: "Agent",
    llm: "LLM",
    llm_model: "ResolvedModel",
    tool_manager: ToolExecutionManager,
    prompt: list[Message],
    response_format: dict[str, Any] | None = None,
    principal: str | None = None,
    messages_out: list[Message] | None = None,
    artifact_storage: "ArtifactStorage | None" = None,
    turn_no: int | None = None,
    tool_calls_as_claims_enabled: bool = False,
    resolve_scoped_call: "Callable[[str], tuple[str, int]] | None" = None,
    await_dispatch_barrier: "Callable[[], Awaitable[None]] | None" = None,
    tools: "list[Tool] | None" = None,
    budget: "PromptGuard | None" = None,
    take_steers: "Callable[[], Awaitable[list[Message]]] | None" = None,
    initial_tool_round: int = 0,
    interrupt: "asyncio.Event | None" = None,
    interrupted_out: "list[bool] | None" = None,
    capped_out: "list[bool] | None" = None,
    wall_capped_out: "list[bool] | None" = None,
    stopped_park_out: "list[YieldToWorker | ToolWaitPark] | None" = None,
    stopped_calls_out: "list[ToolCallPart] | None" = None,
    intercept_context_overflow: bool = False,
    autonomous: bool = False,
    continuations_out: "list[int] | None" = None,
) -> AsyncIterator[StreamEvent]:
    """Run one full agent turn with tool dispatch; stream events live.

    Parameters
    ----------
    agent
        The agent definition (used for ``temperature``).
    llm, llm_model
        LLM client + model resolved by the caller. Every call of the turn
        sends ``llm_model.config`` (the profile's reasoning level and
        ``extended`` knobs) translated for ``llm``'s wire and model, as
        ``stream(extended=...)``; a provider that refuses those settings at
        stream open gets the call once more without them
        (:func:`primer.llm._reasoning.profile_stream`). A missing or empty
        config sends no ``extended`` at all.
    tool_manager
        Source of the tool catalogue + dispatch surface. Pass an
        empty :class:`ToolExecutionManager` if the agent should run
        without tools. Its ``unavailable_toolsets()`` (when it has the
        method) is read before every model call: the toolsets it names
        are told to the model in the system message of the outgoing prompt
        only, never in ``prompt`` or ``messages_out``.
    prompt
        The full prompt at turn start: typically
        ``[system?, *history, *new_user_messages]``.
    response_format
        Optional JSON Schema (or Pydantic class) forwarded to
        ``llm.stream``.
    principal
        Forwarded to every :meth:`ToolExecutionManager.execute` call
        for OAuth-aware MCP toolsets.
    messages_out
        Optional caller-provided list. The helper appends every
        message produced during the turn (assistant message + tool-
        result messages) to it, in order.
    artifact_storage
        When given, every part with an ``artifact_id`` (image/document
        attachments, MCP tool-result media) is resolved to inline
        ``data`` immediately before each ``llm.stream`` call -- an
        adapter only ever reads ``data``/``url``/``file_id``, never
        ``artifact_id``. Re-run every tool round so media a tool
        produces mid-turn is hydrated too, not just the turn's
        starting prompt. ``None`` (the default) is a no-op: callers
        that never resolve a store keep today's behaviour exactly.
    turn_no
        The enclosing session turn's own turn number (01a0518b), read
        by the tool-dispatch seam to scope any ``ToolCallTask`` rows it
        creates when ``tool_calls_as_claims`` is enabled -- see
        ``_dispatch_tool_calls``. A NESTED subagent call
        (``system__invoke_agent``) threads the SAME value through
        unchanged rather than minting its own: it belongs to the outer
        turn, not a fresh one, and scoping it differently would orphan
        its own tool-call scoped ids from the record they need to pair
        against. ``None`` (the default) is a no-op for callers that
        haven't opted into the feature.
    tool_calls_as_claims_enabled
        Whether the tool-dispatch seam should mint independently-claimable
        ``ToolCallTask`` rows for this turn's batch instead of dispatching
        in-process (01a0518b). TOP-LEVEL ONLY, deliberately: unlike
        ``turn_no`` (pure bookkeeping, ambiguity-free to inherit), this
        flag ARMS machinery -- specifically a ``tool_wait`` park, which is
        SESSION-anchored (``parked_state``, the re-arm event, the resume
        coordinator all key off a session row). A nested subagent turn
        (``system__invoke_agent``) has no session row of its own to park
        on, so it is NEVER passed this flag -- ``run_subagent`` /
        ``resume_subagent`` don't even accept it as a parameter, the same
        deliberate scope-cut class as ``artifact_storage``'s own cut for
        that exact surface. A nested batch always dispatches in-process,
        regardless of the enclosing turn's own setting. ``False`` (the
        default) is today's in-process behaviour, unchanged.
    resolve_scoped_call
        Maps a call's RAW provider id (``ToolCallPart.id``, e.g.
        ``"call_0"`` -- the only id the dispatch layer has ever had) to
        ``(scoped_call_id, record_seq)`` -- the ``node:tool:turn_no:seq``
        id the durable ``TOOL_CALL`` record actually carries, and that
        record's own ``messages.jsonl`` seq (01a0518b). The tool-dispatch
        seam cannot construct a ``ToolCallTask`` (or park state
        referencing one) without it: the scoped id does not otherwise
        reach this layer at all (see the 01a0518b ground-truth remap),
        and it must be the SAME string the transcript's own TOOL_CALL
        record carries or the two are never joinable. A successful
        return is also the proof this call's record is durable
        (flushed, not just appended) -- see ``dispatch.py``'s
        ``except ToolWaitPark`` branch and the CoalesceState
        ``tool_call_record_seq`` map it reads from; a caller must never
        raise ``ToolWaitPark`` for a call this failed to resolve.
        A NON-``None`` resolver is required for the notifying/claimable
        split to ever fire, even when ``tool_calls_as_claims_enabled``
        is True -- see ``_dispatch_tool_calls``'s own gate; ``None``
        (the default) falls through to today's in-process behaviour
        unchanged. Nested subagent calls never receive one, matching
        the flag's own scope-cut. A PURE lookup -- no ordering
        side-effect belongs inside it (see ``await_dispatch_barrier``
        below for where a surface's own ordering concern goes instead).
    await_dispatch_barrier
        Optional, additive (01a0518b, graph-surface boundary): awaited
        ONCE per batch, before any call of the batch is resolved or run:
        at the top of ``_dispatch_as_claims`` on the claims path, and
        before the in-process loop otherwise (ticket 01a11cca: a tool that
        delegates writes the records of its run to the log straight away,
        so the batch's own TOOL_CALL rows have to be in the log first, or
        the run's records precede the call that started them and no
        reader can nest them). The chat/workspace surface is a single
        pull-chain (no concurrent producer -- events are consumed the
        instant they're yielded), so ``resolve_scoped_call`` alone is
        always safe there and this stays ``None``. The graph surface's
        live fan-out is NOT a pull-chain: concurrent sibling node tasks
        share one queue, so a node's own tool-dispatch code can race
        ahead of the drainer that populates the very state
        ``resolve_scoped_call`` reads. A graph node binds this to
        ``primer.graph._node_refs.await_tool_dispatch_barrier`` (already
        built for this purpose) so every event IT queued before dispatch
        ran is guaranteed drained first. Once per BATCH, not once per
        call: the whole batch was queued before dispatch runs, so one
        barrier covers every call in it, and it is a pure ordering
        concern -- not a durability proof, unlike ``resolve_scoped_call``
        -- so it must never be folded into that callable's own contract.

    tools
        The tool catalogue to offer the model, already fetched by the caller.
        ``None`` (the default) fetches it from ``tool_manager.list_tools`` at the
        top of the turn, exactly as before, inside the ``interrupt`` scope: a Stop
        during that listing ends the turn like any other. A caller that needs the
        catalogue itself (to size the prompt before the turn starts) fetches it
        once and passes it here so the loop does not fetch it a second time.
    budget
        Optional :class:`PromptGuard`; see its docstring. ``None`` (the default)
        sends every prompt exactly as the loop built it.
    take_steers
        Optional callable returning the messages to deliver now (empty when
        there are none); see :class:`SteerSource`. The loop takes them at the
        top of every round, after the Stop and wall-clock checks and before
        the prompt is hydrated and guarded, and appends them to ``prompt`` and
        ``messages_out``. ``None`` (the default) keeps today's behaviour
        exactly; the callable is never called and no path changes. Only the
        top-level workspace session turn passes one; nested subagent runs
        never do.
    initial_tool_round
        Tool rounds this turn has already spent in earlier attempts (default 0).
        A replay after a context overflow starts with the rounds the rejected attempt
        completed already in its history, and passes how many, so
        ``agent.max_tool_turns`` bounds the TURN and not each attempt.
    interrupt
        Optional Stop signal (the session dispatch sets it). The loop races it
        against every wait for the model's next event, so a model that has not
        produced its first token is stoppable too (see
        :func:`primer.agent.interrupt.interruptible`), and against the listing of
        the tools when the loop makes it itself (``tools`` not given). When it
        fires the turn ends CLEANLY (no exception), after the provider stream is
        closed.
        A call that is already RUNNING is stopped too (slice B1): it runs as its
        own task (:func:`primer.agent.stoppable_call.run_stoppable`) and an
        interruptible call is cancelled (its cleanup, an exec's process-group
        kill, runs before the answer), while one the tool declares not
        interruptible (a file write) is waited for, a few seconds, and keeps its
        real result. A call that finishes first, or in the same wake-up as the
        Stop, always keeps its real result; one with none to give is answered
        ``interrupted: stopped by user ...`` (yielded and appended, so the log
        stays paired), and the turn ends before the next model call.
        The calls of the same batch that have not STARTED do not run: the batch
        is run one call after another, and once the Stop is set each remaining
        call is answered with a synthetic ``not run: stopped by user`` error
        result in place of its real one. A Stop that has landed BEFORE a round's
        batch starts runs none of it, answered the same way (appended to
        ``messages_out`` and yielded), so the history stays valid for the next
        request. Only the call that is RUNNING when the Stop lands can ask to
        park (a timer yield, an approval or answer gate, or a ``tool_wait``
        park). A park that waits on no human decision is ended as a Stop: the
        loop catches the park exception while the event is set, answers the
        round (the calls that finished before the one that asked to wait keep
        their real results, which the dispatch stamps on the exception as it
        leaves; the call that asked to wait, found by its position in the batch
        and not by its id, says ``interrupted: stopped by user ...``; the later
        ones ``not run: stopped by user``; a ``tool_wait`` batch keeps its
        notifying calls' real results), appends to ``interrupted_out``, hands
        the park to ``stopped_park_out`` and returns. A park that asks a PERSON (see
        :data:`primer.model.yield_.YIELD_KIND_PREFIXES`) still parks and the
        Stop is dropped: what they answer later wins. Whenever the park goes
        ahead (no Stop, or a park that asks a person), what the round finished
        before the call that asked to wait is yielded first, as a finished
        batch would yield it, and the park leaves with the round stamped on it
        for its resume (``primer.agent.parked_round``). Calls later in the batch
        are refused once the Stop is set, so they can neither park nor deliver
        a client action. A Cancel
        sets the same event and is treated the same way (the dispatch then ends
        the session instead of resting it). ``None`` (the default) changes
        nothing.
    interrupted_out
        Optional caller-provided list; ``True`` is appended when the turn ended
        because ``interrupt`` fired (the same output-parameter shape as
        ``messages_out``). ``messages_out`` then holds only COMPLETED rounds: the
        interrupted round's partial assistant text is never appended, so it never
        reaches the model's history.
    stopped_park_out
        Optional caller-provided list; the park exception is appended when a Stop
        ended a park (see ``interrupt``). The dispatch needs it: what the park's
        tool had already created (an external tool's pending call row) is cleaned
        up by the cancelled exit, which only the dispatch can reach.
    stopped_calls_out
        Optional caller-provided list; each tool call the Stop CANCELLED or
        ABANDONED (it had no result to give, so it was answered ``interrupted``)
        is appended. Like ``stopped_park_out`` the dispatch needs it: a call
        cancelled after its tool wrote something before it could yield (an
        external tool's pending call row) never reaches the yield, so the
        park-keyed cleanup alone would miss it.
    capped_out
        Optional caller-provided list; ``True`` is appended when the turn ended
        because the model asked for another tool round at ``agent.max_tool_turns``
        (the round that REACHES the cap is answered with ``not executed``
        results, not run). The model's last event was still ``Done(tool_use)``,
        so without this a caller cannot tell a cap trip from a turn that is
        mid-chain. A Stop that lands on the same round wins and is reported
        through ``interrupted_out`` only.
    intercept_context_overflow
        When True, a call whose stream is ONLY a fatal ``Error`` that classifies as a context
        overflow (:func:`primer.common.context_overflow.is_context_overflow_error`: Ollama and Gemini
        yield the provider's 400 instead of raising it) is not yielded: the ``llm_call`` telemetry
        still is (the call did fail), then :class:`~primer.model.chat.TurnStreamOverflow` is raised.
        "Only" means no assistant CONTENT: events that are not content (``Usage``, say) may come
        before the ``Error`` and have been yielded as usual. For a caller that recovers from an
        overflow: the yielded ``Error`` is a terminal record, and a turn that recovers must not carry
        one before its real end. A stream that streamed content
        before the error is not intercepted (that content is already out): it fails as a
        :class:`~primer.model.chat.TurnStreamFailure`, ``Error`` yielded, as before. ``False`` (the
        default) changes nothing.
    autonomous
        Whether the session that owns this turn is self-driving. Only an autonomous turn gets the
        turn-continuation gate (:attr:`Agent.turn_continuation_steps`): when the model ends the turn
        with a final message (no tool calls) and steps remain, the loop makes one more model call in
        the SAME turn, with the outgoing-only notice :data:`TURN_CONTINUATION_NOTICE` riding its
        prompt, asking for the task's completion condition and the in-conversation evidence that it
        is met. Interactive turns (a user is present, and the model ending the turn is the correct
        thing) are never gated. ``False`` (the default) changes nothing for every caller.
    continuations_out
        Optional caller-provided list; the number of continuation steps the turn spent is appended
        once, on the turn's model-stop exit (0 when the gate never fired) - the same output-parameter
        shape as ``interrupted_out``. A turn that ends without reaching that exit - the tool-round
        cap, the wall-clock cap between rounds, an error, a context-overflow intercept - appends
        nothing: those exits own their own attribution. A Stop that lands, or the wall-clock
        deadline crossed on the final-message round, does not withhold the append; it only stops the
        gate from spending a further step, so the count reports the steps spent up to that point
        (0 when none).

    Raises
    ------
    primer.model.except_.AuthRequiredError
        Propagated from a tool dispatch -- callers handle this
        (chat: terminal stream Error; workspace: WAITING transition;
        graph: per-node FAILED).
    primer.model.chat.TurnStreamOverflow
        With ``intercept_context_overflow``: the stream was only a fatal context-overflow ``Error``
        (a :class:`~primer.model.chat.TurnStreamFailure` subclass, so a handler of those catches it).
    primer.model.chat.TurnStreamFailure
        The LLM stream ended in a terminal :class:`Error` for this call
        (e.g. a connect failure), whether or not it produced any
        assistant content first (01a070d6). Callers must not treat an
        unraised return from this generator as success without checking
        for this -- see each caller's own handling.
    """
    if tools is None:
        # A remote toolset can take up to its bound to list (primer.agent.tool_listing): the listing is inside the Stop scope too,
        # so a Stop that lands during it, or before the turn began, ends the turn before a listing starts or a model call is made.
        try:
            async with interruptible(interrupt):
                tools = await tool_manager.list_tools(principal=principal)
        except Interrupted:
            if interrupted_out is not None:
                interrupted_out.append(True)
            return
    # The profile's own settings, translated once for this adapter's wire and
    # model and sent with every call of the turn; empty when the profile asks
    # for none.
    profile_knobs = profile_extended(
        llm, getattr(llm_model, "config", None), model=llm_model.model_name,
    )
    # An agent with soft compaction on: its echoed anchors are stripped from
    # the model's output (streamed text, kept prompt and messages_out alike).
    # Off by default: without the setting nothing below differs from today.
    _soft = getattr(agent, "soft_compaction", None) is not None

    tool_round = initial_tool_round
    # The turn-continuation gate's budget (Agent.turn_continuation_steps): on an
    # autonomous turn, and on a chat that has run a tool round
    # (``autonomous or tool_round > 0``), the model's final message may be
    # asked to justify the completion condition this many times before the
    # turn may end. Measured once per run of the turn, like ``turn_deadline``:
    # a park/resume re-entry starts a fresh run with a fresh budget.
    turn_continuation_steps = max(0, int(getattr(agent, "turn_continuation_steps", 0)))
    continuations_fired = 0
    # The tool-round count the last fired check saw: the exhausted mark
    # (``continuation_exhausted``) needs tool work AFTER the last check, so
    # a plain reply to it ends the turn on the model's own stop reason.
    tool_round_at_last_check = 0
    # Set when the gate just spent a step: the next model call's outgoing prompt carries
    # TURN_CONTINUATION_NOTICE (outgoing copy only, like the two notices below).
    continuation_round_pending = False
    # The turn's wall-clock cap (Agent.max_turn_seconds), measured once at the turn's
    # start: None (the default) means no cap, so the boundary check below is a
    # no-op for every agent that does not set it.
    turn_deadline = (
        time.monotonic() + agent.max_turn_seconds
        if getattr(agent, "max_turn_seconds", None)
        else None
    )
    while True:
        if interrupt is not None and interrupt.is_set():
            # A Stop that landed during the previous round's tool batch (or before the
            # turn began): end here, before spending a model call on it.
            if interrupted_out is not None:
                interrupted_out.append(True)
            return
        if turn_deadline is not None and time.monotonic() >= turn_deadline:
            # The turn's wall-clock cap is reached between rounds: end here, before
            # spending a model call on the next round. Like the Stop above, the turn
            # ends without a new terminal (whatever the last round delivered stands);
            # the flag carries the attribution. A round already in flight is the one
            # bounded round the turn may overshoot the deadline by.
            if wall_capped_out is not None:
                wall_capped_out.append(True)
            logger.warning(
                "agent loop: reached max_turn_seconds cap; ending turn cleanly "
                "(agent_id=%s, max_turn_seconds=%s, tool_round=%d)",
                getattr(agent, "id", None), agent.max_turn_seconds, tool_round,
            )
            return
        if take_steers is not None:
            # A message queued while the turn runs reaches the model at the next
            # round boundary, after the Stop and wall-clock checks (a Stop wins,
            # the message stays queued) and before hydration and the guard, so
            # the guard sees and numbers it like any other message. The loop
            # only APPENDS, so the delivered message keeps its identity across
            # calls and an anchor an edit planned before the delivery named
            # still resolves to the same message.
            delivered = await take_steers()
            if delivered:
                prompt = prompt + delivered
                if messages_out is not None:
                    messages_out.extend(delivered)
        if artifact_storage is not None:
            prompt = await hydrate_prompt_parts(artifact_storage, prompt)
        if budget is not None:
            # The loop's own ``prompt`` stays the unreduced accumulation: a guard
            # that prunes must re-derive (or re-apply a recorded set) on every
            # call, never rely on this variable carrying its previous output.
            send_prompt = await budget.before_call(prompt, tools=tools)
            # Unreduced messages keep their identity through a guard, so "sent unchanged" is decidable.
            guard_state = (
                "kept" if len(send_prompt) == len(prompt) and all(a is b for a, b in zip(send_prompt, prompt))
                else "reduced"
            )
        else:
            send_prompt = prompt
            guard_state = "none"
        # An MCP toolset that could not list its tools was left out of ``tools``; the model is told so (design 20 Q4). Added
        # to the OUTGOING copy only, after the guard has judged the real prompt: ``prompt`` (what the next round extends)
        # and ``messages_out`` (what is persisted) never carry it, because it describes this turn's catalogue and the next
        # turn lists again. Read through ``getattr``: a duck-typed manager without the method sends the prompt as it was.
        unavailable_toolsets = getattr(tool_manager, "unavailable_toolsets", None)
        if unavailable_toolsets is not None:
            send_prompt = with_system_notice(send_prompt, unavailable_toolsets_notice(unavailable_toolsets()))
        # The budget-tail note. On the round at ``max_tool_turns - 1`` - the last round whose tool
        # calls are executed (the cap round's calls are answered, not run) - the model is told the turn
        # ends after the next round, so a capped turn can end on its answer instead of being cut off
        # mid-search. Outgoing copy only, like the toolset notice above: the prompt the turn keeps and
        # the messages it persist never carry it, and it rides this round's own call (no extra call).
        # A turn without a cap, or one that ends earlier, never sees it.
        if agent.max_tool_turns is not None and tool_round + 1 == agent.max_tool_turns - 1:
            send_prompt = with_system_notice(send_prompt, TOOL_TURN_TAIL_NOTE)
        # The turn-continuation notice: the previous round ended on the model's final message and
        # the gate spent a step to continue (below), so this round's outgoing prompt asks the model
        # for the completion condition and the in-conversation evidence before the turn may end.
        # It rides as a trailing USER message, not in the system message: the prompt otherwise ends
        # on the model's own final assistant message, which the agent-runtime providers refuse
        # ("history must end with a user or tool message") and which a chat API would read as a
        # prefill to continue rather than a question to answer. Outgoing copy only, exactly like
        # the two notices above and the soft-compaction note: the prompt the turn keeps and the
        # messages it persist never carry it, and a reasoning-only retry of this round re-sends the
        # same prompt with it. When the soft-compaction guard already appended its note this round,
        # the notice joins that same trailing user message, so the call never ends on two user
        # messages in a row.
        if continuation_round_pending:
            send_prompt = with_closing_user_notice(send_prompt, TURN_CONTINUATION_NOTICE)
            continuation_round_pending = False
        # A reasoning-only or empty round (the stream ended cleanly with no
        # convertible content) is re-invoked on the SAME round - same
        # send_prompt, same tools - up to ``reasoning_only_retries`` times before
        # the turn fails. A retried attempt must leave no trace in the turn log
        # (no half round, no duplicate Done), so the round's events are buffered
        # instead of yielded live and delivered only once the round's outcome is
        # known: a good round delivers them, a round that finally fails delivers
        # the last attempt's, a retried attempt's are dropped. Hard errors and
        # intercepted overflows never retry.
        reasoning_only_retries = max(0, int(getattr(agent, "reasoning_only_retries", 0)))
        for retry_attempt in range(1 + reasoning_only_retries):
            # A fresh attempt: this call's events and terminal start clean, so a
            # retried attempt's can never leak into the attempt that follows.
            buffered: list[StreamEvent] = []
            stripper = _AnchorStreamStripper() if _soft else None
            held_done: StreamEvent | None = None
            pending: list[StreamEvent] = []  # non-content events, delivered at round end
            call_t0 = time.monotonic()
            call_usage: Usage | None = None
            stream = profile_stream(
                llm,
                profile_knobs,
                model=llm_model.model_name,
                messages=send_prompt,
                temperature=agent.temperature,
                max_output_tokens=agent.max_output_tokens,
                response_format=response_format,
                tools=tools,
                # A tool_choice is meaningless with no tools, and on Anthropic the
                # response_format emulation rejects an explicit one (finding 2.2):
                # the turn with a schema and no tools used to die with ConfigError.
                tool_choice="auto" if tools else None,
            )
            stream_it = stream.__aiter__()
            try:
                while True:
                    try:
                        # The scope wraps ONLY the await, never the yield below: it cancels the
                        # task that entered it (see primer.agent.interrupt).
                        async with interruptible(interrupt):
                            event = await stream_it.__anext__()
                    except StopAsyncIteration:
                        break
                    except Interrupted:
                        if held_done is None:
                            raise
                        # The terminal event is already in, so the round is COMPLETE and only the
                        # end of the stream is left to drain. A Stop here must not discard it
                        # (that would drop a tool call the model had finished asking for), and a
                        # provider that never closes the stream must not hold the Stop for the
                        # stall timeout: close it and treat it as the end of the stream. The
                        # completed round is KEPT, but its tool calls are not run: the Stop is
                        # already set, so the check after the stream answers each call
                        # ``not run: stopped by user`` and ends the turn before the next model call.
                        aclose = getattr(stream_it, "aclose", None)
                        if aclose is not None:
                            with contextlib.suppress(Exception):
                                await aclose()
                        break
                    buffered.append(event)
                    if isinstance(event, Usage):
                        call_usage = event
                    if isinstance(event, (Done, Error)) and held_done is None:
                        # Held so the llm_call event below reaches consumers
                        # FIRST: the record it becomes must land inside this
                        # turn's seq window, and a DONE record closes that
                        # window (primer/session/timeline.py). Error is a
                        # terminal too - letting it through closed the window
                        # before the telemetry landed, so every errored
                        # turn's trace came up empty (live finding
                        # 2026-08-25). ``buffered`` keeps the original order
                        # for output_to_message.
                        held_done = event
                        continue
                    if isinstance(event, (TextDelta, ToolCallStart, ToolCallDelta, ToolCallEnd)):
                        # Content streams live as before: consumers reacting to the model's
                        # words (the UI, a run closed mid-stream) must not wait for the round.
                        # A soft-compaction agent's echoed anchors are stripped on the way
                        # out (at most a few characters are held back per part); the kept
                        # prompt and messages_out are stripped where the message is built.
                        if stripper is not None and isinstance(event, TextDelta):
                            emitted = stripper.feed(event.index, event.text)
                            if emitted:
                                yield event.model_copy(update={"text": emitted})
                        else:
                            yield event
                    else:
                        # Non-content events (reasoning, usage, ...) are delivered at the
                        # round's end instead. A round that gets retried has NO content events
                        # (that is what ``no_content`` is), so a retried attempt's whole stream
                        # stays out of the turn log.
                        pending.append(event)
            except Interrupted:
                # Stop landed while waiting for the model (its first event, or between
                # chunks). Counted like any call (a stream that was cut short is
                # not an "ok" and not lost), but no ``llm_call`` record is produced:
                # like a stream that raises, an interrupted one has no Done to precede.
                # The round's non-content events were deferred, not yet yielded: deliver
                # them so a Stop still shows what the model had produced, as the live
                # yield did (the terminal Done/Error stay held, not yielded).
                if stripper is not None:
                    for index, tail in stripper.finalize():
                        yield TextDelta(index=index, text=tail)
                for ev in pending:
                    yield ev
                elapsed = _observe_llm_call(llm_model, call_t0, call_usage, "interrupted")
                await _emit_llm_called(
                    tool_manager, llm_model, call_usage, elapsed, "interrupted",
                )
                aclose = getattr(stream_it, "aclose", None)
                if aclose is not None:
                    with contextlib.suppress(Exception):
                        await aclose()
                if interrupted_out is not None:
                    interrupted_out.append(True)
                return
            except Exception:
                err_elapsed = _observe_llm_call(
                    llm_model, call_t0, call_usage, "error",
                )
                await _emit_llm_called(
                    tool_manager, llm_model, call_usage, err_elapsed, "error",
                )
                for ev in pending:
                    yield ev
                raise
            call_status = "error" if isinstance(held_done, Error) else "ok"
            # The stream is done: the soft-compaction stripper's held tail (a
            # trailing anchor the model may have been completing) is flushed
            # now, the trailing anchor stripped.
            if stripper is not None:
                for index, tail in stripper.finalize():
                    yield TextDelta(index=index, text=tail)
            try:
                assistant_msg = output_to_message(buffered)
                if _soft:
                    # An anchor the model echoed at the very start or very end of a
                    # text part never reaches the transcript (the kept prompt and
                    # messages_out alike): one leading and one trailing strip, a
                    # mid-text anchor left alone.
                    assistant_msg = assistant_msg.model_copy(
                        update={
                            "parts": [
                                part.model_copy(update={"text": strip_anchor(part.text)})
                                if isinstance(part, TextPart)
                                else part
                                for part in assistant_msg.parts
                            ]
                        }
                    )
                no_content: ValueError | None = None
            except ValueError as exc:
                assistant_msg, no_content = None, exc
            # An error-only overflow stream, for a caller that recovers: the Error is held back, not yielded.
            intercepted = (
                intercept_context_overflow
                and no_content is not None
                and isinstance(held_done, Error)
                and is_context_overflow_error(held_done)
            )
            if budget is not None:
                budget.after_call(call_usage)
            elapsed = _observe_llm_call(llm_model, call_t0, call_usage, call_status)
            estimated_input = _observe_prompt_estimate(llm_model, call_usage, send_prompt, tools)
            await _emit_llm_called(
                tool_manager, llm_model, call_usage, elapsed, call_status,
            )
            llm_call_event = ExtendedEvent(
                extended=_LlmCall(
                    profile_id=llm_model.profile_id,
                    provider_id=llm_model.provider_id,
                    model=llm_model.model_name,
                    input_tokens=call_usage.input_tokens if call_usage else None,
                    output_tokens=call_usage.output_tokens if call_usage else None,
                    estimated_input_tokens=estimated_input,
                    cached_input_tokens=call_usage.cached_input_tokens if call_usage else None,
                    context_length=llm_model.context_length if estimated_input is not None else None,
                    guard=guard_state,
                    duration_ms=max(0, int(elapsed * 1000)),
                    status=call_status,
                )
            )
            # Decided BEFORE the round's ``Done`` is delivered, so the durable ``done`` record of the round that trips the
            # cap says so (the model's own ``tool_use`` stays in ``raw_reason``) instead of reading as a mid-chain tool
            # round. The order is the one the checks below use: a Stop that already landed beats the cap (the ``llm_call``
            # event above is the last suspension point a Stop can land in before this decision). The capped round's ``Done``
            # is delivered AFTER the refusal results (the cap branch below): the ``done`` closes the turn's window
            # (``closes_turn``), and the results belong inside it.
            will_cap = (
                not intercepted
                and no_content is None
                and assistant_msg is not None
                and not isinstance(held_done, Error)
                and any(isinstance(p, ToolCallPart) for p in assistant_msg.parts)
                and not (interrupt is not None and interrupt.is_set())
                and agent.max_tool_turns is not None
                and tool_round + 1 >= agent.max_tool_turns
            )
            capped_done: Done | None = None
            if will_cap and isinstance(held_done, Done):
                capped_done = held_done.model_copy(update={"stop_reason": "tool_turn_cap"})

            # The turn-continuation gate, decided BEFORE the round's ``Done`` is delivered, the
            # same way as the cap above (a durable ``done`` record cannot be rewritten afterwards):
            # on a turn the check runs on - an autonomous turn, or a chat that has run a tool
            # round - a round that ends the turn with a final message (no tool
            # calls) either CONTINUES the turn with one more model call (a step of
            # ``Agent.turn_continuation_steps`` remains, no Stop landed, the wall-clock deadline
            # was not crossed - the same rule as the reasoning-only retry above) or, once the
            # steps are spent, ends it with the terminal record saying the gate ran. The mark
            # needs tool work after the last check (``tool_round >
            # tool_round_at_last_check``): a plain reply to the last check ends the turn on the
            # model's own stop reason.
            will_continue_turn = (
                (autonomous or tool_round > 0)
                and turn_continuation_steps > 0
                and no_content is None
                and assistant_msg is not None
                and not isinstance(held_done, Error)
                and not any(isinstance(p, ToolCallPart) for p in assistant_msg.parts)
                and continuations_fired < turn_continuation_steps
                and not (interrupt is not None and interrupt.is_set())
                and not (turn_deadline is not None and time.monotonic() >= turn_deadline)
            )
            exhausted_done: Done | None = None
            if (
                autonomous
                and turn_continuation_steps > 0
                and no_content is None
                and assistant_msg is not None
                and not isinstance(held_done, Error)
                and not any(isinstance(p, ToolCallPart) for p in assistant_msg.parts)
                and continuations_fired >= turn_continuation_steps
                and not (interrupt is not None and interrupt.is_set())
                and isinstance(held_done, Done)
                and tool_round > tool_round_at_last_check
            ):
                # The gate spent its whole budget and the model still ends the turn: the record
                # says the gate ran (the model's own reason stays in ``raw_reason``); a Stop that
                # landed wins and the ``Done`` stays as the model sent it.
                exhausted_done = held_done.model_copy(
                    update={"stop_reason": "continuation_exhausted"},
                )

            # A model refusal (content_filter) with no convertible content: every retry would
            # re-send the same prompt, including the same refused content, and refuse again
            # identically, so it is never retried (unlike an ordinary reasoning-only/empty round).
            is_refusal = isinstance(held_done, Done) and held_done.stop_reason == "content_filter"

            # A retried attempt's events are dropped entirely (never
            # delivered) - no half round, no duplicate Done in the turn log.
            # Every other outcome is delivered now that the round is known.
            retried = (
                no_content is not None
                and not intercepted
                and not isinstance(held_done, Error)
                and not is_refusal
                and retry_attempt < reasoning_only_retries
                and not (interrupt is not None and interrupt.is_set())
                # A round that ends at/past the deadline does not spend a new model
                # call after the turn's time is up (same rule as the Stop above).
                and not (turn_deadline is not None and time.monotonic() >= turn_deadline)
            )
            if not retried:
                # The round's deferred events (in stream order), then its llm_call -
                # the same relative order as the live yield had. A retried round's are
                # dropped with the attempt (never delivered).
                for ev in pending:
                    yield ev
                yield llm_call_event

            if no_content is not None:
                exc = no_content
                if intercepted:
                    raise TurnStreamOverflow(
                        held_done,
                        partial_messages=[],
                        rounds_completed=tool_round,
                    ) from exc
                if isinstance(held_done, Error):
                    # 01a070d6: an error-only stream (e.g. an LLM connect
                    # failure) used to end here quietly - the ERROR record
                    # already yielded above is durable, but nothing told the
                    # caller the TURN failed, so every caller read this as an
                    # ordinary empty completion. A hard error is never retried.
                    if held_done is not None:
                        yield held_done
                    raise TurnStreamFailure(
                        held_done,
                        partial_messages=[],
                        rounds_completed=tool_round,
                    ) from exc
                if is_refusal:
                    # The model declined outright (``claude_code`` maps the CLI's raw
                    # "refusal" to "content_filter", matching anthropic.py): retrying would
                    # just resend the same refused content and refuse again, so this fails
                    # at once with its own code instead of masquerading as a reasoning-only
                    # or empty response.
                    logger.warning(
                        "agent loop: LLM refused to respond (agent_id=%s, error=%s)",
                        getattr(agent, "id", None), exc,
                    )
                    if held_done is not None:
                        yield held_done
                    raise TurnStreamFailure(
                        Error(
                            code="model_refusal",
                            message="the model declined to respond (stop reason: refusal or "
                            "content filter). It will likely decline again while the same "
                            "content is in the conversation: remove that content or start a "
                            "new session.",
                            fatal=True,
                        ),
                        partial_messages=[],
                        rounds_completed=tool_round,
                    ) from exc
                if retried:
                    # A reasoning-only or empty round with a retry left: re-invoke the
                    # LLM on the SAME round (same send_prompt, same tools). The attempt's
                    # events were buffered above and are dropped - never delivered. (A
                    # Stop that already landed makes ``retried`` false: a model call
                    # after the user said stop would make Stop a lie, so the turn fails
                    # here, as before.)
                    logger.warning(
                        "agent loop: LLM stream produced no assistant message; "
                        "retrying the same round (agent_id=%s, attempt=%d/%d, error=%s)",
                        getattr(agent, "id", None), retry_attempt + 1,
                        reasoning_only_retries, exc,
                    )
                    continue
                # Empty stream, no error: the LLM legitimately produced
                # nothing. The last attempt's events were delivered just
                # above, so the turn log (and a watching user) sees what
                # the model did; the orchestrator would otherwise treat
                # the turn as a quiet success and tight-loop the LLM.
                # Log enough to make the situation diagnosable from
                # production logs.
                logger.warning(
                    "agent loop: LLM stream produced no assistant message; "
                    "ending turn without persisting (event_count=%d, error=%s)",
                    len(buffered), exc,
                )
                # D-A3-03: this is a failure, not a quiet empty success. A
                # reasoning model that burns its output thinking (the default
                # converter drops ReasoningDelta) or one that simply said
                # nothing used to end the turn with the session looking
                # healthy; fail it the way the sibling branches above do, and
                # the existing failure exit stamps last_turn_error.
                if held_done is not None:
                    yield held_done
                raise TurnStreamFailure(
                    Error(
                        code="reasoning_only_response",
                        message="the LLM stream ended without any convertible content "
                        "(reasoning-only or empty response)",
                        fatal=True,
                    ),
                    partial_messages=[],
                    rounds_completed=tool_round,
                ) from no_content

            if held_done is not None and not intercepted and capped_done is None and exhausted_done is None:
                yield held_done

            if messages_out is not None:
                messages_out.append(assistant_msg)

            if isinstance(held_done, Error):
                # 01a070d6: partial-content-then-error. output_to_message only
                # raises on ZERO convertible content, so any TextDelta before
                # the terminal error lets this succeed with a truncated-but-
                # normal-looking assistant message - worse than the empty
                # case, since it reads as a complete answer rather than an
                # obviously-empty one. The ERROR record is already durable;
                # this is what tells the turn itself it failed.
                raise TurnStreamFailure(
                    held_done,
                    partial_messages=[assistant_msg],
                    rounds_completed=tool_round,
                )
            # A good round: its events were delivered above. On to the tool
            # processing below.
            break

        tool_calls = [
            p for p in assistant_msg.parts if isinstance(p, ToolCallPart)
        ]
        if not tool_calls:
            # The turn-continuation gate: on a turn the check runs on (an
            # autonomous turn, or a chat that has run a tool round) whose
            # ``turn_continuation_steps`` budget has a step left, the model's final message
            # is NOT allowed to end the turn yet - the loop makes one more model call in this
            # SAME turn (the notice above rides its outgoing prompt, never the persisted
            # history) asking the model to justify the completion condition first. A step is a
            # normal round: the assistant message it extends the prompt with is this one, and
            # every cap, the deadline and a Stop still bound what follows (decided above,
            # where a landed Stop or a crossed deadline keeps ``will_continue_turn`` false).
            if will_continue_turn:
                continuations_fired += 1
                continuation_round_pending = True
                tool_round_at_last_check = tool_round
                prompt = prompt + [assistant_msg]
                logger.warning(
                    "agent loop: turn-continuation gate fired (agent_id=%s, step=%d/%d, "
                    "tool_round=%d)",
                    getattr(agent, "id", None), continuations_fired,
                    turn_continuation_steps, tool_round,
                )
                continue
            # The turn ends here on the model's word: report the steps it spent (0 when the
            # gate never fired) - the one model-stop exit that does not continue.
            if continuations_out is not None:
                continuations_out.append(continuations_fired)
            if exhausted_done is not None:
                yield exhausted_done
            return

        # ``and not will_cap`` is DEFENSIVE ONLY and is not covered by a test: nothing suspends between the decision
        # above and this check (the capped ``Done`` is delivered from inside the cap branch, after it), so a Stop
        # cannot land in between and the guard never changes the outcome. It keeps the record (``tool_turn_cap``) and
        # ``capped_out`` / ``interrupted_out`` in agreement if a suspension point is ever added there.
        if interrupt is not None and interrupt.is_set() and not will_cap:
            # A Stop that landed as the model finished (or while its terminal event was draining). The
            # model already asked for these calls, but the user has since said stop: running a
            # destructive one now would make Stop a lie. None of the round runs; each call is answered so
            # the history stays valid for the next request. A call that has already STARTED is another
            # matter (see ``_dispatch_tool_calls``): this only covers a Stop that lands before the batch begins.
            for answer_event in _answer_undispatched(tool_calls, _STOPPED_REFUSAL, messages_out):
                yield answer_event
            if interrupted_out is not None:
                interrupted_out.append(True)
            return

        tool_round += 1
        if will_cap:
            # The assistant keeps emitting tool calls. Force-stop the turn
            # before dispatching another round so a model that never stops
            # cannot spend tokens / loop unbounded.
            logger.warning(
                "agent loop: reached max_tool_turns cap; force-stopping turn "
                "(agent_id=%s, max_tool_turns=%s, tool_round=%d)",
                getattr(agent, "id", None), agent.max_tool_turns, tool_round,
            )
            # The assistant message with these tool calls is already in messages_out and
            # will be persisted. Left unanswered it makes every later request invalid
            # (Anthropic and OpenAI chat both reject a tool_use / tool_calls with no
            # tool_result after it) and nothing recovers it. Answer each call with an
            # error result instead of dropping it: the model is told its call was not
            # run, and the same result is yielded so the durable log stays paired too.
            for answer_event in _answer_undispatched(tool_calls, _TOOL_CAP_REFUSAL, messages_out):
                yield answer_event
            if capped_out is not None:
                capped_out.append(True)
            if capped_done is not None:
                yield capped_done
            return

        # A call whose streamed argument JSON was truncated or malformed must NOT run on the
        # adapter's ``{}`` fallback (finding 2.5): the model gets an error result naming the
        # parse failure and resends a complete call, instead of a tool acting on arguments
        # it never sent. The Stop and cap branches above already answered the whole round,
        # so only the round that is about to dispatch reaches this filter.
        round_calls = list(tool_calls)  # the round's call order, for the merged tool message below
        invalid_calls = [call for call in tool_calls if _arguments_invalid(call, buffered)]
        invalid_by_id = {
            call.id: ToolResultPart(id=call.id, output=_INVALID_ARGS_REFUSAL, error=True)
            for call in invalid_calls
        }
        if invalid_calls:
            for answer_event in _answer_undispatched(invalid_calls, _INVALID_ARGS_REFUSAL, messages_out):
                yield answer_event
            tool_calls = [call for call in tool_calls if call.id not in invalid_by_id]
            # A round whose calls are ALL malformed does not end the turn (review 2026-11-23,
            # 2.5 round 1): the refusal tells the model to resend a complete call, and the
            # round already counts toward max_tool_turns. The loop continues with an empty
            # batch; the merged refusal message below is what the next prompt carries.

        client_actions: list[_ClientAction] = []
        try:
            tool_result_msgs = await _dispatch_tool_calls(
                tool_calls,
                tool_manager=tool_manager,
                principal=principal,
                actions_out=client_actions,
                tool_calls_as_claims_enabled=tool_calls_as_claims_enabled,
                resolve_scoped_call=resolve_scoped_call,
                await_dispatch_barrier=await_dispatch_barrier,
                interrupt=interrupt,
                stopped_calls_out=stopped_calls_out,
            )
        except (YieldToWorker, ToolWaitPark) as park:
            # A Stop that landed while the call that asks to wait was running (it can raise its park in the same
            # wake-up as the Stop, before a cancel reaches it) would be dropped by parking: the console then
            # offers no Stop, and the timer later runs the work
            # the user tried to stop. A park that waits on no human decision ends the turn as a Stop instead: the
            # round is answered, so the history stays valid, and the caller sees the interruption exactly as for
            # a Stop before the batch. A park that asks a person still parks (what they answer later wins).
            if (
                interrupt is None
                or not interrupt.is_set()
                or (isinstance(park, YieldToWorker) and asks_a_person(park.yielded))
            ):
                if isinstance(park, YieldToWorker):
                    # The park leaves in the middle of the round: what finished before the call that asks to wait is
                    # reported now, as a finished batch reports it, and the park carries the rest to its resume.
                    for finished_event in _report_finished_before_park(park, client_actions):
                        yield finished_event
                raise
            for answer_event in _answer_a_stopped_park(park, tool_calls, client_actions, messages_out):
                yield answer_event
            if interrupted_out is not None:
                interrupted_out.append(True)
            if stopped_park_out is not None:
                stopped_park_out.append(park)
            return
        # Delivery frames go out BEFORE the results so the session log
        # reads tool_call -> client_action -> tool_result, matching the
        # notifying contract (deliver, then answer).
        if invalid_by_id:
            # The refusals ride in the SAME tool message the dispatched results
            # form (one message, call order), in the persisted history and the
            # next prompt alike: the assistant message's calls are answered in
            # the order they were made, and no id is answered twice (review
            # 2026-11-23, 2.5 round 1: the refusal used to reach only
            # messages_out, so the next model call saw an assistant message
            # with every call and a tool result for the valid ones only, which
            # Anthropic answers with 400 and OpenAI chat rejects).
            if messages_out is not None:
                # _answer_undispatched appended the refusals as their own tool
                # message above. On a completed batch that would answer them
                # twice once the merged message lands, so it is replaced; on a
                # round that PARKS the merge never runs and the separate
                # message is what the persisted history keeps (the park carries
                # no answer of its own for the refused calls, and the resume's
                # tool message holds only the round's dispatched answers).
                messages_out.pop()
            dispatch_by_id = {
                part.id: part
                for msg in tool_result_msgs
                for part in msg.parts
                if isinstance(part, ToolResultPart)
            }
            tool_result_msgs = [
                Message(
                    role="tool",
                    parts=[
                        invalid_by_id[call.id]
                        if call.id in invalid_by_id
                        else dispatch_by_id[call.id]
                        for call in round_calls
                    ],
                )
            ]
        for action in client_actions:
            yield ExtendedEvent(extended=action)
        for trm in tool_result_msgs:
            if messages_out is not None:
                messages_out.append(trm)
            for part in trm.parts:
                # The refused calls' result events went out with the answers
                # above (before the dispatch, as before); only the dispatched
                # results are yielded here.
                if isinstance(part, ToolResultPart) and part.id not in invalid_by_id:
                    synth = ExtendedEvent(
                        extended=_ExecutorToolResult(
                            call_id=part.id,
                            output=part.output,
                            error=part.error,
                            metadata=part.metadata,
                        )
                    )
                    yield synth

        prompt = prompt + [assistant_msg, *tool_result_msgs]


def _partition_notifying(
    calls: list[ToolCallPart], tool_manager: ToolExecutionManager,
) -> tuple[list[ToolCallPart], list[ToolCallPart]]:
    """Split a tool-call batch into ``(notifying, claimable)``.

    Each subset keeps its calls in their original relative order from
    ``calls``.

    01a0518b: the eventual tool-dispatch seam needs exactly this
    partition to know which calls in a batch it may ever schedule as
    independent ``ToolCallTask`` rows (``claimable``) versus which it
    must always answer inline, regardless of ``tool_calls_as_claims`` -
    a notifying call (S3 spec section 3: the runner answers it itself
    with a synthetic success, the park machinery is never entered) has
    nothing to park ON in the first place, so routing it through the
    claim machinery would be pure overhead for zero behavioural
    difference. Extracted as its own pure function, ahead of
    ``_dispatch_tool_calls`` actually consuming it, so the partition
    logic is independently testable before the dispatch loop itself is
    rewritten to branch on it.
    """
    notifying: list[ToolCallPart] = []
    claimable: list[ToolCallPart] = []
    for call in calls:
        if tool_manager.is_notifying(call.name):
            notifying.append(call)
        else:
            claimable.append(call)
    return notifying, claimable


async def _may_become_jobs(calls: list[ToolCallPart], tool_manager: ToolExecutionManager) -> bool:
    """No call is the caller's own to answer and, inside a graph node, none may wait."""
    from primer.graph._node_identity import current_graph_node_id

    if current_graph_node_id() is not None:
        # shortcut: the job runner builds a session's agent only, so a graph node's job cannot wait yet; rounds with a
        # call that may wait stay in the turn until it can build a node's agent.
        return all([await tool_manager.is_task_claim_safe(call) for call in calls])
    return not any([await tool_manager.is_client_side(call) for call in calls])


async def _dispatch_tool_calls(
    calls: list[ToolCallPart],
    *,
    tool_manager: ToolExecutionManager,
    principal: str | None,
    actions_out: list[_ClientAction],
    tool_calls_as_claims_enabled: bool = False,
    resolve_scoped_call: "Callable[[str], tuple[str, int]] | None" = None,
    await_dispatch_barrier: "Callable[[], Awaitable[None]] | None" = None,
    interrupt: "asyncio.Event | None" = None,
    stopped_calls_out: "list[ToolCallPart] | None" = None,
) -> list[Message]:
    """Dispatch tool calls; return tool-role messages to feed back to the LLM.

    AuthRequiredError propagates so the caller can react. All other
    :class:`PrimerError` instances are converted to
    ``ToolResultPart(error=True)`` by the manager itself; the
    defensive catch here is belt-and-braces for adapter bugs.

    In the in-process loop the calls run one after another, and ``interrupt`` (the Stop
    signal) is checked before each one: once the Stop is set every call that has NOT
    started is answered ``not run: stopped by user`` instead of running, so a Stop pressed
    during call 1 does not see calls 2..N execute. The batch is still answered in full, in
    order, so the history stays paired. A call that is RUNNING when the Stop lands is
    handled by :func:`primer.agent.stoppable_call.run_stoppable` (slice B1): it is
    cancelled, or waited for if its tool is not interruptible, or it keeps its real result
    if it finishes first; a call with no result to give is answered ``interrupted: stopped
    by user ...``. The claims path
    (:func:`_dispatch_as_claims`) parks the batch and is not covered by this per-call check. A park raised by the
    call that was RUNNING when the Stop landed leaves through the exception: ``run_agent_turn`` ends it as a Stop
    (see its ``interrupt`` parameter).

    When ``tool_calls_as_claims_enabled``, the round's claimable calls (see :func:`_partition_notifying`) may run as
    jobs (:func:`_may_become_jobs`) and it is worth it (:func:`primer.agent.job_plan.plan_jobs`: two may overlap and one
    of them changes something), routes to :func:`_dispatch_as_claims` instead, which never returns normally -- it raises
    :class:`~primer.model.yield_.ToolWaitPark`. Otherwise the round runs in the turn; with the switch on, a round of only
    read-only calls runs side by side.

    ``await_dispatch_barrier`` (graph surface only, ``None`` elsewhere) is awaited ONCE per batch before the in-process loop runs a call:
    the graph's drainer writes a node's ToolCallStart/ToolCallEnd asynchronously, and a tool that delegates writes its run's records
    itself, so without the wait a run's records could land before the call row that started it. The claims path awaits it inside
    :func:`_dispatch_as_claims` instead (never both).
    """
    if tool_calls_as_claims_enabled and resolve_scoped_call is not None:
        notifying_calls, claimable_calls = _partition_notifying(calls, tool_manager)
        if claimable_calls and await _may_become_jobs(claimable_calls, tool_manager):
            traits = [await tool_manager.call_traits(call) for call in claimable_calls]
            after = plan_jobs(traits)
            if after is not None:
                return await _dispatch_as_claims(
                    notifying_calls,
                    claimable_calls,
                    tool_manager=tool_manager,
                    principal=principal,
                    actions_out=actions_out,
                    resolve_scoped_call=resolve_scoped_call,
                    await_dispatch_barrier=await_dispatch_barrier,
                    after=after,
                    repeatable=[t.read_only for t in traits],
                )

    if await_dispatch_barrier is not None:
        await await_dispatch_barrier()

    # With tool jobs on, a round that stays in the turn still runs its read-only calls side by side.
    if (
        (tool_calls_as_claims_enabled or getattr(tool_manager, "parallel_readonly_tool_calls", False))
        and len(calls) > 1
        and not (interrupt is not None and interrupt.is_set())
        and all([await tool_manager.is_parallel_safe(call) for call in calls])
    ):
        return await _dispatch_parallel(
            calls, tool_manager=tool_manager, principal=principal, interrupt=interrupt, stopped_calls_out=stopped_calls_out,
        )

    result_parts: list[ToolResultPart] = []
    for index, call in enumerate(calls):
        if interrupt is not None and interrupt.is_set():
            result_parts.extend(
                ToolResultPart(id=skipped.id, output=_STOPPED_REFUSAL, error=True) for skipped in calls[index:]
            )
            break
        # See _partition_notifying's docstring for why a notifying call
        # (checked the same way here) can never become a ToolCallTask row.
        if tool_manager.is_notifying(call.name):
            actions_out.append(
                _ClientAction(
                    call_id=call.id,
                    name=call.name,
                    arguments=dict(call.arguments or {}),
                )
            )
            # Notifying class (S3 spec section 3): the runner answers the
            # call itself with a successful synthetic tool_result and keeps
            # looping. The park machinery is never entered.
            result_parts.append(
                await tool_manager.deliver_notifying(call, principal=principal)
            )
            continue
        try:
            if interrupt is None:
                rp = await tool_manager.execute(call, principal=principal)
            else:
                # Its own task, raced against the Stop (see primer.agent.stoppable_call): an interruptible call is
                # cancelled, one that is not is waited for, and a call that finishes keeps its real result. None
                # means the Stop fired and the call has none to give: the same "interrupted" answer a Stop at a
                # park gets. A call it gives up on is abandoned through its CallScope (what it and every subagent it
                # started still emit is dropped by the delegation recorder), on the Stop path and on a hard Cancel.
                result = await run_stoppable(
                    lambda: tool_manager.execute(call, principal=principal),
                    interrupt=interrupt,
                    interruptible=lambda: tool_manager.is_interruptible_call(call),
                    name=call.name,
                )
                if result is None:
                    if stopped_calls_out is not None:
                        stopped_calls_out.append(call)
                    result = ToolResultPart(id=call.id, output=_PARK_STOPPED_REFUSAL, error=True)
                rp = result
        except AuthRequiredError:
            raise
        except YieldToWorker as park:
            # Say where in this batch the call asked to wait, what had finished before it and which calls come after
            # it, as the exception leaves (a Stop that ends the park answers the round from these; a park keeps the
            # finished results and the calls after it, so its resume answers every call of the round:
            # ``primer.agent.parked_round``). The outermost batch stamps last, so a nested yield carries the OUTER
            # position, not the subagent's.
            park.batch_index = index
            park.completed_results = list(result_parts)
            park.remaining_calls = list(calls[index + 1:])
            raise
        except PrimerError as exc:  # defence-in-depth.
            rp = ToolResultPart(id=call.id, output=redact_credentials(str(exc)), error=True)
        result_parts.append(rp)
    if not result_parts:
        return []
    return [Message(role="tool", parts=list(result_parts))]


async def _dispatch_parallel(
    calls: list[ToolCallPart],
    *,
    tool_manager: ToolExecutionManager,
    principal: str | None,
    interrupt: "asyncio.Event | None",
    stopped_calls_out: "list[ToolCallPart] | None",
) -> list[Message]:
    """Run a batch of calls that :meth:`ToolExecutionManager.is_parallel_safe` approved at the same time; answer in call order (L9).

    Each call is its own task, raced against the Stop exactly as a serial call is (:func:`run_stoppable`), so a Stop cancels the ones still
    running and every call is answered: finished calls keep their real results, the others the same "interrupted" answer. A
    :class:`PrimerError` becomes that call's error result (as in the serial loop); an :class:`AuthRequiredError` (or anything else) cancels
    the siblings and propagates. No call here can park, so there is no park stamping.
    """

    async def run_one(call: ToolCallPart) -> tuple[ToolResultPart, bool]:
        try:
            if interrupt is None:
                return await tool_manager.execute(call, principal=principal), False
            result = await run_stoppable(
                lambda: tool_manager.execute(call, principal=principal),
                interrupt=interrupt,
                interruptible=lambda: tool_manager.is_interruptible_call(call),
                name=call.name,
            )
            if result is None:
                return ToolResultPart(id=call.id, output=_PARK_STOPPED_REFUSAL, error=True), True
            return result, False
        except AuthRequiredError:
            raise
        except PrimerError as exc:  # defence-in-depth, as in the serial loop.
            return ToolResultPart(id=call.id, output=redact_credentials(str(exc)), error=True), False

    tasks = [asyncio.ensure_future(run_one(call)) for call in calls]
    try:
        outcomes = await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    result_parts: list[ToolResultPart] = []
    for call, (part, stopped) in zip(calls, outcomes, strict=True):
        if stopped and stopped_calls_out is not None:
            stopped_calls_out.append(call)
        result_parts.append(part)
    return [Message(role="tool", parts=result_parts)]


async def _dispatch_as_claims(
    notifying_calls: list[ToolCallPart],
    claimable_calls: list[ToolCallPart],
    *,
    tool_manager: ToolExecutionManager,
    principal: str | None,
    actions_out: list[_ClientAction],
    resolve_scoped_call: "Callable[[str], tuple[str, int]]",
    await_dispatch_barrier: "Callable[[], Awaitable[None]] | None" = None,
    after: "list[tuple[int, ...]] | None" = None,
    repeatable: "list[bool] | None" = None,
) -> list[Message]:
    """Answer notifying calls inline, then park the claimable batch.

    ``after`` and ``repeatable`` are per claimable call, in order (:func:`primer.agent.job_plan.plan_jobs` and the
    call's read-only flag); the park carries them by scoped id.

    Never returns normally -- always raises
    :class:`~primer.model.yield_.ToolWaitPark`. ``notifying_calls`` are
    answered synchronously first (S3 spec section 3, unchanged from the
    in-process path: they have nothing to park on), but since raising
    discards this function's own return value, their results ride on
    the exception's ``notifying_results`` field rather than a normal
    ``[Message]`` return -- see ``ToolWaitPark``'s own docstring for why
    that keeps "every sibling ``ToolCallTask`` row" the single
    reassembly truth instead of a second, parallel one.

    01a0518b: ``resolve_scoped_call`` is called for EVERY call in this
    batch, notifying and claimable alike -- not just to learn the
    scoped id, but because a successful return is itself the "this
    call's TOOL_CALL record is durable" proof (see
    ``run_agent_turn``'s own docstring on the parameter). This function
    intentionally does nothing with the ``record_seq`` half of the
    pair beyond that check: the ``except ToolWaitPark`` handler that
    actually constructs ``ToolCallTask`` rows already has direct
    ``_CoalesceState`` access and re-derives it there, so nothing here
    needs to carry it across the exception boundary too.

    ``await_dispatch_barrier`` (graph surface only) is awaited ONCE
    here (and, on the in-process path, once in ``_dispatch_tool_calls``;
    never both), before resolving ANY call in the batch -- notifying and
    claimable alike need the drainer caught up, and the whole batch was
    already queued before this function ever runs, so one await covers
    it (see ``run_agent_turn``'s own docstring for the full reasoning
    on why this is separate from ``resolve_scoped_call``'s pure-lookup
    contract).
    """
    if await_dispatch_barrier is not None:
        await await_dispatch_barrier()

    notifying_results: list[tuple[str, ToolResultPart]] = []
    call_ids: dict[str, str] = {}
    for call in notifying_calls:
        actions_out.append(
            _ClientAction(
                call_id=call.id,
                name=call.name,
                arguments=dict(call.arguments or {}),
            )
        )
        rp = await tool_manager.deliver_notifying(call, principal=principal)
        scoped_id, _record_seq = resolve_scoped_call(call.id)
        notifying_results.append((scoped_id, rp))
        call_ids[scoped_id] = call.id

    outstanding_task_ids: list[str] = []
    for call in claimable_calls:
        scoped_id, _record_seq = resolve_scoped_call(call.id)
        outstanding_task_ids.append(scoped_id)
        call_ids[scoped_id] = call.id

    # Synthetic, non-pub/sub identifier (ToolWaitPark's own docstring) --
    # keyed on the first outstanding task so it is at least deterministic
    # and traceable back to this batch, not that anything ever looks it
    # up by value.
    event_key = f"tool_wait:{outstanding_task_ids[0]}"

    raise ToolWaitPark(
        outstanding_task_ids=outstanding_task_ids,
        event_key=event_key,
        notifying_results=notifying_results,
        call_ids=call_ids,
        after={
            outstanding_task_ids[i]: [outstanding_task_ids[j] for j in waits]
            for i, waits in enumerate(after or [])
            if waits
        },
        repeatable={scoped_id for scoped_id, ok in zip(outstanding_task_ids, repeatable or []) if ok},
    )


__all__ = ["run_agent_turn"]
