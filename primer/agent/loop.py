"""Shared single-turn agent loop: the inner LLM and tool-dispatch loop of both the agent executor (chat / workspace) and
the graph executor (per node).

Each ``llm.stream`` call gets the prompt, ``response_format``, the manager's tool catalogue and the profile's config;
toolsets the manager left out of the turn are named in a notice on the system message of the SENT prompt only, never
persisted. Content is yielded live, except the reply to the finish check, which waits until its meaning is known
(``primer.agent.finish_check``). Tool calls are dispatched through the manager, answered as
``_ExecutorToolResult`` events and appended for the next call; the loop ends on a non-tool stop or a stream with nothing
convertible. Messages go into the caller's ``messages_out``. A reply cut by the model's length limit goes on in one
more call and stays ONE message with one ``Done`` (``primer.agent.cut_reply``).

A call that asks to park (``YieldToWorker``) leaves mid-round: the finished calls' client actions and results are
yielded first, the park carries them and the calls after it, and the round is NOT appended to ``messages_out``; the
resume answers every call of it (``primer.agent.parked_round``).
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
from primer.agent.cut_reply import (
    CUT_CALL_REFUSAL,
    CUT_REPLY_NOTICE,
    RESTARTED_NOTICE,
    adds_nothing,
    joined,
    refuse_a_cut_result,
    repeated_reply,
    repeats,
    so_far,
    unfinished_call_ends,
)
from primer.agent.finish_check import (
    AFTER_CHECK_NOTE,
    FORMAT_CONTINUATION_NOTICE,
    TURN_CONTINUATION_NOTICE,
    HeldCheck,
    judge_reply,
    message_text,
)
from primer.agent.interrupt import Interrupted, interruptible
from primer.agent.job_plan import plan_jobs
from primer.agent.lost_connection import LOST_CALL_REFUSAL, LOST_REPLY_NOTICE, Lost, next_call
from primer.agent.stoppable_call import run_stoppable
from primer.agent.tool_listing import unavailable_toolsets_notice, with_closing_user_notice, with_system_notice
from primer.agent.tool_manager import ToolExecutionManager
from primer.common.context_overflow import is_context_overflow, is_context_overflow_error
from primer.common.log import redact_credentials
from primer.coordinator.wait_signal import waiting_to_retry
from primer.llm._reasoning import profile_extended, profile_stream
from primer.llm._tokenizer.char_fallback import count_tokens_char_fallback
from primer.media.hydrate import hydrate_prompt_parts
from primer.model.chat import (
    Done,
    Error,
    ExtendedEvent,
    Message,
    ReasoningDelta,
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
    _ModelRetry,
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
# ... and when a Stop landed while the call was RUNNING and it has no result to report: it asked to park, or the Stop
# cancelled or abandoned it. It started and never reported a result, so it cannot say "not run". One wording for all
# three. (The calls that finished before it keep their real results.)
_PARK_STOPPED_REFUSAL = "interrupted: stopped by user (the call may have run, and its result was not recorded)"
# ... and when the call's streamed argument JSON was truncated or malformed: the adapter's ``{}`` is the model's cut-off
# arguments, not empty ones, so the tool is answered, not run on them, and the model resends a complete call.
_INVALID_ARGS_REFUSAL = (
    "not run: your tool call's arguments were truncated or malformed and could "
    "not be parsed as a JSON object. Send the complete arguments and retry the call."
)
# The note on the round at ``max_tool_turns - 1``, the last whose calls run: it commits the model to an answer instead
# of being cut off. Neutral wording by design: a turn mechanic, whatever the task.
TOOL_TURN_TAIL_NOTE = (
    "This is the last round on which your tool calls will be executed: tool calls requested after this round "
    "will not be executed, and the turn will end. Commit to your final answer with the evidence you have "
    "gathered so far, or make one last tool call now so you can answer on the next round."
)


def _arguments_invalid(call: ToolCallPart, buffered: Sequence[StreamEvent]) -> bool:
    """Whether the raw argument fragments of ``call`` fail to parse as the JSON object the adapter settled on (``{}``).

    No fragments, or a blank joined stream (Anthropic sends one empty ``partial_json`` fragment for a no-argument call),
    is trusted. The double-decode mirrors :func:`primer.llm._openai_common.parse_tool_arguments`, so the loop agrees
    with what the adapter accepted.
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
    """Answer every call of a round the loop is NOT going to run with a synthetic ERROR result (``results`` for the
    calls with an answer of their own, else ``text``).

    An unanswered tool call leaves the history invalid for the provider (Anthropic 400s every later request, OpenAI
    rejects it), so this appends the ``tool`` message to ``messages_out`` FIRST, before any event, so closing the
    generator early cannot unpair it, and yields an ``_ExecutorToolResult`` per call (the durable log). Callers must
    yield what it yields.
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

    Delivered client actions go out first. A ``tool_wait`` batch keeps its notifying calls' real results. An in-process
    park keeps the results of the finished calls (stamped by :func:`_dispatch_tool_calls`), answers the waiting one "may
    have run" and the later ones as never started. The waiting one is found by position, not ``park.tool_call_id``,
    which for a nested yield is the inner call's raw id and can equal an outer one. With no stamp every call is "may
    have run": never "not run" for one that might have.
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
    """The events of the calls a round finished before the call that asked to park: their client actions first, then one
    ``tool_result`` each, as a finished batch reports them.

    The batch otherwise reports only once it has run everything, so a mid-round park would lose them. Nothing goes into
    ``messages_out``: the park carries the round and the resume answers it in one ``tool`` message.
    """
    for action in client_actions:
        yield ExtendedEvent(extended=action)
    for part in park.completed_results or []:
        yield ExtendedEvent(
            extended=_ExecutorToolResult(call_id=part.id, output=part.output, error=part.error, metadata=part.metadata)
        )


class PromptGuard(Protocol):
    """The seam through which a caller may reduce the prompt before each model call.

    :meth:`before_call` gets the accumulated prompt and tool catalogue before EVERY ``llm.stream`` and its result is
    sent; :meth:`after_call` gets the call's ``Usage`` (or ``None``). Only the OUTGOING prompt changes: ``messages_out``
    is never touched, so a reduction is ephemeral and the record stays raw. The loop owns no policy.
    """

    async def before_call(
        self, prompt: list[Message], *, tools: list[Tool],
    ) -> list[Message]: ...

    def after_call(self, usage: "Usage | None") -> None: ...


class SteerSource(Protocol):
    """The seam through which a caller hands the turn loop queued messages.

    :meth:`take` is called at the top of every round, after the Stop and wall-clock checks and before hydration and the
    guard, and what it returns is appended to the prompt and ``messages_out``. :meth:`settle` is the caller's own hook,
    not called by the loop.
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

    Per text part, the text is held while it could still grow into a leading anchor, then one strip is applied; the last
    :data:`_ANCHOR_SPAN_MAX` characters are held until the part is done, then one trailing strip. It matches
    :func:`primer.agent.context_edits.strip_anchor`; an anchor mid-reply stays.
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
    """Record one model call against the per-profile instruments; returns the elapsed seconds.

    This is the ONE model-call seam every executor shares, so each call is counted once.
    """
    elapsed = time.monotonic() - t0
    # ``llm_model.provider_id`` is None for an aggregated profile; prometheus_client would label it the literal "None",
    # so fall back to the profile id, as the trace-row display consumers do.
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
    """Record ``usage.input_tokens / estimate`` on ``llm_prompt_estimate_ratio`` and return the estimate; a call with no
    usage gives ``None``, records nothing (not a zero) and does not walk the prompt.

    The estimate is the compaction trigger's heuristic over the prompt as SENT (after the guard), one local pass that
    changes no decision.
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
    waits_for_model: bool = True,
    interrupted_out: "list[bool] | None" = None,
    capped_out: "list[bool] | None" = None,
    wall_capped_out: "list[bool] | None" = None,
    stopped_park_out: "list[YieldToWorker | ToolWaitPark] | None" = None,
    stopped_calls_out: "list[ToolCallPart] | None" = None,
    intercept_context_overflow: bool = False,
    autonomous: bool | None = None,
    continuations_out: "list[int] | None" = None,
) -> AsyncIterator[StreamEvent]:
    """Run one full agent turn with tool dispatch, streaming events live.

    Parameters:

    * ``agent``: the definition (for ``temperature``).
    * ``llm``, ``llm_model``: every call sends ``llm_model.config`` (reasoning, ``extended``) translated for the wire,
      as ``stream(extended=...)``; a provider that refuses those settings at stream open gets the call once more without
      them (:func:`primer.llm._reasoning.profile_stream`); an empty config sends no ``extended``.
    * ``tool_manager``: catalogue and dispatch; an empty :class:`ToolExecutionManager` runs without tools. Its
      ``unavailable_toolsets()`` is read before every model call and named in the system message of the OUTGOING prompt
      only.
    * ``prompt``: ``[system?, *history, *new_user_messages]``. ``response_format``: forwarded to ``llm.stream``.
      ``principal``: forwarded to every tool call (OAuth-aware MCP toolsets). ``messages_out``: optional list; every
      assistant and tool-result message is appended in order.
    * ``artifact_storage``: resolves every ``artifact_id`` part to inline ``data`` before EVERY ``llm.stream`` call
      (adapters read ``data``/``url``/``file_id`` only); ``None`` is a no-op.
    * ``turn_no``: the session turn's number, scoping the ``ToolCallTask`` rows. A nested ``system__invoke_agent``
      threads the SAME value, as it belongs to the outer turn; a new one would orphan its scoped ids.
    * ``tool_calls_as_claims_enabled``: TOP-LEVEL ONLY. It arms a session-anchored ``tool_wait`` park, so a nested
      subagent (no session row) is never passed it and always dispatches in-process.
    * ``resolve_scoped_call``: raw provider id to ``(scoped_call_id, record_seq)`` of the call's durable TOOL_CALL
      record, the SAME id the record carries. A PURE lookup; a successful return proves the record is flushed, so
      ``ToolWaitPark`` must never be raised for a call it failed to resolve. With ``None`` (and in every nested run)
      nothing becomes a job.
    * ``await_dispatch_barrier``: awaited ONCE per batch, before any call is resolved or run: a tool that delegates
      writes its run's records at once, so the batch's TOOL_CALL rows must be in the log first. Graph surface only
      (``primer.graph._node_refs.await_tool_dispatch_barrier``), where sibling nodes share one queue and dispatch can
      race the drainer that fills the state ``resolve_scoped_call`` reads. It orders, it does not prove durability, so
      never fold it into ``resolve_scoped_call``.
    * ``tools``: an already fetched catalogue; ``None`` fetches it inside the ``interrupt`` scope. ``budget``: a
      :class:`PromptGuard`. ``take_steers``: taken at the top of every round (:class:`SteerSource`); only the top-level
      workspace session turn passes one.
    * ``initial_tool_round``: rounds earlier attempts of this turn spent, so ``agent.max_tool_turns`` bounds the TURN,
      not each attempt.
    * ``interrupt``: the Stop signal (a Cancel sets it too; the dispatch then ends the session). It ends the turn
      CLEANLY, raced against every wait for the model and against the tool listing. A running call is cancelled if
      interruptible, else waited for a few seconds, keeping its real result; one with none answers ``interrupted:
      stopped by user ...`` and unstarted calls ``not run: stopped by user``. A park that waits on no person is ended as
      a Stop (the loop answers the round and hands the park to ``stopped_park_out``); a park that asks a PERSON
      (:data:`primer.model.yield_.YIELD_KIND_PREFIXES`) still parks and the Stop is dropped.
    * ``interrupted_out``: gets ``True`` when ``interrupt`` ended the turn; ``messages_out`` then holds only COMPLETED
      rounds, never the partial assistant text.
    * ``waits_for_model``: whether a failed call is made again for as long as it takes; False (nobody can stop the turn)
      makes the quick retries and then fails.
    * ``stopped_park_out``, ``stopped_calls_out``: the park a Stop ended, and each call it cancelled or abandoned, so
      the dispatch can clean up what their tools had created (a pending external tool call row).
    * ``capped_out``: ``True`` when the model asked for a tool round at ``agent.max_tool_turns`` (those calls answer
      ``not executed``); a Stop on the same round is reported through ``interrupted_out`` only.
    * ``intercept_context_overflow``: a stream that is ONLY a fatal ``Error`` classified as a context overflow
      (non-content events may precede it) raises :class:`~primer.model.chat.TurnStreamOverflow` instead of yielding it
      (the ``llm_call`` telemetry is still yielded). A stream that streamed content first fails as a
      ``TurnStreamFailure``.
    * ``autonomous``: who gets the turn-continuation gate (``Agent.turn_continuation_steps``): a final message with
      steps left makes one more model call in the SAME turn, with :data:`TURN_CONTINUATION_NOTICE` on the outgoing
      prompt. True is an unattended session, always gated; False a chat, never; None a turn with no session of its own
      (a graph's agent node, a subagent), gated once it has run a tool round. That call's reply replaces the message only
      when it calls tools or says it is a new answer (:mod:`primer.agent.finish_check`); else it is logged as reasoning.
    * ``continuations_out``: the steps spent, appended once on the model-stop exit (0 if none); the cap, deadline, error
      and overflow exits append nothing.

    A text reply that stops on ``max_tokens`` with no ``agent.max_output_tokens`` set is not the end: the loop asks for
    the rest (:mod:`primer.agent.cut_reply`). A Stop, the wall clock or an error ends it like any other call.

    Raises:

    * :class:`~primer.model.except_.AuthRequiredError` from a tool dispatch (chat: terminal Error; workspace: WAITING;
      graph: node FAILED).
    * :class:`~primer.model.chat.TurnStreamOverflow`, a ``TurnStreamFailure`` subclass.
    * :class:`~primer.model.chat.TurnStreamFailure`: the stream ended in a terminal ``Error``, content or not; a caller
      must not treat an unraised return as success without checking. Also a reply that only repeats itself, and, with
      ``autonomous`` None, one that ends cut.
    """
    if tools is None:
        # The remote-toolset listing is inside the Stop scope, so a Stop during it, or before the turn began, ends the
        # turn before a listing or a model call starts.
        try:
            async with interruptible(interrupt):
                tools = await tool_manager.list_tools(principal=principal)
        except Interrupted:
            if interrupted_out is not None:
                interrupted_out.append(True)
            return
    # The profile's settings, translated once for this adapter's wire and model; empty when it asks for none.
    profile_knobs = profile_extended(
        llm, getattr(llm_model, "config", None), model=llm_model.model_name,
    )
    # Soft compaction only: echoed anchors are stripped from the model's output. Off by default.
    _soft = getattr(agent, "soft_compaction", None) is not None

    tool_round = initial_tool_round
    # The turn-continuation budget (``Agent.turn_continuation_steps``), spent on an unattended (autonomous) turn, and on
    # a graph's agent node or a subagent once it has run a tool; never in a chat, where the person is the check.
    # Per run of the turn, like ``turn_deadline``: a park/resume re-entry gets a fresh one.
    turn_continuation_steps = max(0, int(getattr(agent, "turn_continuation_steps", 0)))
    continuations_fired = 0
    # Active while the next call answers the check: the questioned message's ``Done`` and that call's content wait there.
    check = HeldCheck()
    # A reply cut by the length limit: its text so far and the ``Done`` of its last piece, held until it is whole.
    cut_text = ""
    cut_done: Done | Error | None = None
    cut_notice = CUT_REPLY_NOTICE
    # Set while the call before the next one broke: how long to wait, and how often it happened.
    lost: Lost | None = None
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
            for ev in check.release():
                yield ev
            if interrupted_out is not None:
                interrupted_out.append(True)
            return
        if turn_deadline is not None and time.monotonic() >= turn_deadline:
            # The wall-clock cap is checked between rounds: end here, without a new terminal, before spending a model
            # call; the flag carries the attribution. A round in flight may overshoot it by one.
            if cut_text and not check.active and messages_out is not None:
                messages_out.append(so_far(cut_text))
            for ev in check.release():
                yield ev
            if cut_done is not None:
                yield cut_done      # the log writes the streamed text only at a ``Done``
            if wall_capped_out is not None:
                wall_capped_out.append(True)
            logger.warning(
                "agent loop: reached max_turn_seconds cap; ending turn cleanly "
                "(agent_id=%s, max_turn_seconds=%s, tool_round=%d)",
                getattr(agent, "id", None), agent.max_turn_seconds, tool_round,
            )
            return
        try:
            if take_steers is not None and not cut_text:
                # A message queued mid-turn reaches the model at the next round boundary, after the Stop and wall-clock
                # checks (a Stop wins, it stays queued) and before hydration and the guard. The loop only APPENDS, so a
                # delivered message keeps its identity and an anchor an edit planned against it still resolves.
                delivered = await take_steers()
                if delivered:
                    # The reply now answers the new message, so it is an ordinary round and the questioned one is done.
                    for ev in check.release():
                        yield ev
                    prompt = prompt + delivered
                    if messages_out is not None:
                        messages_out.extend(delivered)
            if artifact_storage is not None:
                prompt = await hydrate_prompt_parts(artifact_storage, prompt)
            if budget is not None:
                # ``prompt`` stays the unreduced accumulation: a guard that prunes must re-derive on every call, never
                # rely on this variable holding its previous output.
                send_prompt = await budget.before_call(prompt, tools=tools)
                # Unreduced messages keep their identity through a guard, so "sent unchanged" is decidable.
                unchanged = len(send_prompt) == len(prompt) and all(a is b for a, b in zip(send_prompt, prompt))
                guard_state = "kept" if unchanged else "reduced"
            else:
                send_prompt = prompt
                guard_state = "none"
        except Exception:
            for ev in check.release():
                yield ev
            raise
        # An MCP toolset that could not list is named to the model in the OUTGOING copy only, after the guard judged the
        # real prompt: ``prompt`` and ``messages_out`` never carry it, as it describes this turn's catalogue.
        # ``getattr``: a duck-typed manager without the method sends the prompt unchanged.
        unavailable_toolsets = getattr(tool_manager, "unavailable_toolsets", None)
        if unavailable_toolsets is not None:
            send_prompt = with_system_notice(send_prompt, unavailable_toolsets_notice(unavailable_toolsets()))
        # On the round at ``max_tool_turns - 1`` the model is told the turn ends after the next round, so a capped turn
        # can end on an answer. Outgoing copy only, like the toolset notice above: the kept prompt and messages never
        # carry it, and it costs no extra call.
        if agent.max_tool_turns is not None and tool_round + 1 == agent.max_tool_turns - 1:
            send_prompt = with_system_notice(send_prompt, TOOL_TURN_TAIL_NOTE)
        # The check asks as a trailing USER message: otherwise the prompt ends on the model's own assistant message,
        # which agent-runtime providers refuse and a chat API reads as a prefill. Every later round says that the
        # message ending the turn replaces the earlier one. Outgoing copy only, one with a soft-compaction note.
        if check.active:
            send_prompt = with_closing_user_notice(
                send_prompt, TURN_CONTINUATION_NOTICE if response_format is None else FORMAT_CONTINUATION_NOTICE,
            )
        elif continuations_fired:
            send_prompt = with_closing_user_notice(send_prompt, AFTER_CHECK_NOTE)
        elif send_prompt and send_prompt[-1].role == "assistant":
            # Started again with no new message, and the last word is the model's own.
            send_prompt = with_closing_user_notice(send_prompt, RESTARTED_NOTICE)
        if cut_text:
            # Behind every notice, and never shown to the guard: it numbers messages, and half a reply is none yet.
            send_prompt = [*send_prompt, so_far(cut_text), Message(role="user", parts=[TextPart(text=cut_notice)])]
        # A reasoning-only or empty round is re-invoked on the SAME round (same prompt and tools) up to
        # ``reasoning_only_retries`` times. A retried attempt must leave no trace in the log, so the round's events are
        # buffered and delivered once its outcome is known. Hard errors and intercepted overflows never retry.
        reasoning_only_retries = max(0, int(getattr(agent, "reasoning_only_retries", 0)))
        retry_attempt = 0
        while True:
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
                # The rest of a reply is not a whole document; the joined reply is what gets validated.
                response_format=None if cut_text else response_format,
                tools=tools,
                # No ``tool_choice`` without tools: Anthropic's response_format emulation rejects an explicit one.
                tool_choice="auto" if tools else None,
            )
            broke: Lost | None = None
            held_ends: list[ToolCallEnd] = []
            held_text: list[TextDelta] = []
            goes_over = bool(cut_text) and lost is not None     # as long as a retry only says what the reply already has
            stream_it = stream.__aiter__()
            if lost is not None:
                yield ExtendedEvent(
                    extended=_ModelRetry(attempt=lost.calls, wait_seconds=lost.wait, code=lost.error.code)
                )
            try:
                if lost is not None:
                    # The stream is not opened before its first ``__anext__``. A Stop ends the wait like any other.
                    # The worker is told the turn is only waiting, so other work can be claimed meanwhile.
                    waited_from = time.monotonic()
                    with waiting_to_retry():
                        async with interruptible(interrupt):
                            await asyncio.sleep(lost.wait)
                    if turn_deadline is not None:
                        turn_deadline += time.monotonic() - waited_from
                    call_t0 = time.monotonic()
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
                        # The terminal event is in, so the round is COMPLETE and only the end of the stream is left. A
                        # Stop must neither discard it (a finished tool call would be dropped) nor wait out the stall
                        # timeout on a provider that never closes: close and treat it as the end. The round is KEPT; the
                        # check after the stream answers each call ``not run: stopped by user``.
                        aclose = getattr(stream_it, "aclose", None)
                        if aclose is not None:
                            with contextlib.suppress(Exception):
                                await aclose()
                        break
                    buffered.append(event)
                    if lost is not None and len(buffered) == 1 and not isinstance(event, (Done, Error)):
                        # Reasoning is delivered at the round's end, so the live state is told here.
                        yield ExtendedEvent(extended=_ModelRetry(attempt=lost.calls, wait_seconds=0, answered=True))
                    if isinstance(event, Usage):
                        call_usage = event
                    if isinstance(event, (Done, Error)) and held_done is None:
                        # Held so the llm_call event reaches consumers FIRST: its record must land inside the turn's seq
                        # window, and a DONE or Error record closes it (primer/session/timeline.py), so an errored turn
                        # would have an empty trace. ``buffered`` keeps the original order for output_to_message.
                        held_done = event
                        continue
                    if lost is not None and isinstance(event, ToolCallEnd):
                        # The end is what puts a call on the transcript. Held until the stream is whole, so that no
                        # number of broken retries adds to it.
                        held_ends.append(event)
                        continue
                    if isinstance(event, (TextDelta, ToolCallStart, ToolCallDelta, ToolCallEnd)):
                        # Content streams live, so consumers reacting to the model's words do not wait for the round,
                        # except in the check round. Echoed anchors are stripped on the way out here; the kept prompt and
                        # ``messages_out`` are stripped where the message is built.
                        if stripper is not None and isinstance(event, TextDelta):
                            emitted = stripper.feed(event.index, event.text)
                            if not emitted:
                                continue
                            event = event.model_copy(update={"text": emitted})
                        if goes_over and isinstance(event, TextDelta):
                            # Held like the ends: a model that begins again on every retry would fill the transcript.
                            held_text.append(event)
                            if "".join(e.text for e in held_text) in cut_text:
                                continue
                            goes_over = False
                            for ev in held_text:
                                if check.active:
                                    check.reply.append(ev)
                                else:
                                    yield ev
                            held_text = []
                            continue
                        if check.active:
                            check.reply.append(event)
                        else:
                            yield event
                    else:
                        # Non-content events (reasoning, usage, ...) are delivered at the
                        # round's end instead. A round that gets retried has NO content events
                        # (that is what ``no_content`` is), so a retried attempt's whole stream
                        # stays out of the turn log.
                        pending.append(event)
            except Interrupted:
                # A Stop landed while waiting for the model. Counted like any call, but no ``llm_call`` record: an
                # interrupted stream has no Done to precede. Deliver the deferred non-content events, so a Stop still
                # shows what the model produced (the terminal Done/Error stay held).
                for ev in [*check.release(), *held_text]:
                    yield ev
                if stripper is not None:
                    for index, tail in stripper.finalize():
                        yield TextDelta(index=index, text=tail)
                for ev in [*held_ends, *pending]:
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
            except Exception as exc:
                if held_done is None:
                    broke = next_call(
                        exc, llm=llm, before=lost, received=buffered, interrupt=interrupt, endless=waits_for_model, so_far=cut_text,
                    )
                if cut_text and not buffered and is_context_overflow(exc):
                    held_done = Error(code="context_length_exceeded", message=str(exc), fatal=True)
                elif broke is not None:
                    held_done = broke.error
                else:
                    err_elapsed = _observe_llm_call(
                        llm_model, call_t0, call_usage, "error",
                    )
                    await _emit_llm_called(
                        tool_manager, llm_model, call_usage, err_elapsed, "error",
                    )
                    for ev in [*check.release(), *held_text, *held_ends, *pending]:
                        yield ev
                    raise
            call_status = "error" if isinstance(held_done, Error) else "ok"
            # A broken connection does not end the turn: the call is made again after a wait, going on from what came.
            if broke is None and isinstance(held_done, Error):
                broke = next_call(
                    held_done, llm=llm, before=lost, received=buffered, interrupt=interrupt, endless=waits_for_model, so_far=cut_text,
                )
            lost = broke
            # The stream is done: the soft-compaction stripper's held tail (a
            # trailing anchor the model may have been completing) is flushed
            # now, the trailing anchor stripped.
            began_again = lost is not None and bool(held_text)
            if not began_again:
                for ev in held_text:
                    if check.active:
                        check.reply.append(ev)
                    else:
                        yield ev
            if stripper is not None and not began_again:
                for index, tail in stripper.finalize():
                    if check.active:
                        check.reply.append(TextDelta(index=index, text=tail))
                    else:
                        yield TextDelta(index=index, text=tail)
            # Some adapters never finish a call the limit cut, and a call with no end is dropped without a word.
            cut_calls: set[str] = set()
            if lost is None:
                for end in held_ends:
                    if check.active:
                        check.reply.append(end)
                    else:
                        yield end
            if isinstance(held_done, Done) and held_done.stop_reason == "max_tokens":
                for end in unfinished_call_ends(buffered):
                    cut_calls.add(end.id)
                    buffered.append(end)
                    if check.active:
                        check.reply.append(end)
                    else:
                        yield end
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
            piece = message_text(assistant_msg) if assistant_msg is not None else ""
            # The prompt with the reply so far in it does not fit the window: no call can write the rest, so the reply
            # ends cut. Nothing to recover: a replay would write a second reply behind the first.
            out_of_room = (
                bool(cut_text) and assistant_msg is None
                and isinstance(held_done, Error) and is_context_overflow_error(held_done)
            )
            if out_of_room:
                held_done = cut_done
            if cut_text:
                # A call that adds nothing ends the reply with what it had, unless it was refused or cut again.
                if assistant_msg is None and lost is None and (
                    out_of_room
                    or isinstance(held_done, Error)
                    or (isinstance(held_done, Done) and held_done.stop_reason not in ("content_filter", "max_tokens"))
                ):
                    assistant_msg, no_content = so_far(""), None
                if assistant_msg is not None:
                    assistant_msg = joined(cut_text, assistant_msg)
            lost_reply = no_progress = False
            if lost is not None:
                calls = [p for p in assistant_msg.parts if isinstance(p, ToolCallPart)] if assistant_msg is not None else []
                if calls:
                    # None of them ran. The transcript has the ones it shows answered; the model's history keeps neither
                    # the calls nor the answers, or every broken call would make the next prompt longer.
                    unseen = {end.id for end in held_ends}
                    for answer_event in _answer_undispatched(
                        [c for c in calls if c.id not in unseen], LOST_CALL_REFUSAL, None,
                    ):
                        if check.active:
                            check.reply.append(answer_event)
                        else:
                            yield answer_event
                    assistant_msg = assistant_msg.model_copy(
                        update={"parts": [p for p in assistant_msg.parts if not isinstance(p, ToolCallPart)]}
                    )
                if piece.strip() or (piece and cut_text):
                    lost_reply = True
                    if cut_text and (began_again or adds_nothing(cut_text, piece)):
                        no_progress = True
                        assistant_msg = so_far(cut_text)    # nothing new to keep
                else:
                    assistant_msg = None
            # The model's length limit stopped a reply the agent set no cap on: it goes on, unless time is up.
            cut = (
                agent.max_output_tokens is None
                and isinstance(held_done, Done)
                and held_done.stop_reason == "max_tokens"
                and assistant_msg is not None
                and bool(message_text(assistant_msg))
                and not any(isinstance(p, ToolCallPart) for p in assistant_msg.parts)
            )
            goes_on = lost_reply or (
                cut and not out_of_room and not (turn_deadline is not None and time.monotonic() >= turn_deadline)
            )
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
            # One record for a run of failures, plus one for each call that used tokens.
            recorded = lost is None or lost.calls == 1 or call_usage is not None
            if recorded:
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
            if lost is not None and assistant_msg is None:
                # Nothing to go on from: the same call again. What it did send (reasoning) is dropped with it.
                logger.warning(
                    "agent loop: the model call's connection broke; asking again (agent_id=%s, attempt=%d, wait=%.1fs, "
                    "code=%s)",
                    getattr(agent, "id", None), lost.calls, lost.wait, lost.error.code,
                )
                if recorded:
                    yield ExtendedEvent(extended=llm_call_event.extended.model_copy(update={"no_done": True}))
                continue
            if goes_on and not lost_reply and cut_text and repeats(cut_text, piece):
                for ev in [*check.release(), *pending, llm_call_event, held_done]:
                    yield ev
                if messages_out is not None:
                    messages_out.append(assistant_msg)
                raise repeated_reply(assistant_msg, tool_round)
            if goes_on:
                for ev in [] if no_progress else pending:
                    if not isinstance(ev, Usage):       # the reply's one ``Done`` carries the last call's usage
                        yield ev
                if recorded:
                    yield ExtendedEvent(extended=llm_call_event.extended.model_copy(update={"no_done": True}))
                cut_text = message_text(assistant_msg)
                # What ends the reply if no more of it comes (no room, no time): cut, and not the failure that was retried.
                cut_done = held_done if isinstance(held_done, Done) else Done(stop_reason="max_tokens", raw_reason="connection_lost")
                cut_notice = LOST_REPLY_NOTICE if lost_reply else CUT_REPLY_NOTICE
                break
            # Decided BEFORE the round's ``Done`` is delivered, so the durable record of the round that trips the cap
            # says so (``raw_reason`` keeps the model's). A Stop that landed beats the cap. The capped ``Done`` is
            # delivered AFTER the refusal results (the cap branch below): ``closes_turn`` closes the window, and the
            # results belong inside it.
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

            # The turn-continuation gate, decided BEFORE the ``Done`` is delivered (a durable ``done`` cannot be
            # rewritten): a final message either CONTINUES with one more call (a step remains, no Stop, deadline not
            # crossed) or, once the steps are spent and tool work followed the last check, ends with the terminal record
            # saying the gate ran.
            will_continue_turn = (
                (autonomous or (autonomous is None and tool_round > 0))
                and turn_continuation_steps > 0
                and not out_of_room
                and no_content is None
                and assistant_msg is not None
                and not isinstance(held_done, Error)
                and not any(isinstance(p, ToolCallPart) for p in assistant_msg.parts)
                and continuations_fired < turn_continuation_steps
                and not (interrupt is not None and interrupt.is_set())
                and not (turn_deadline is not None and time.monotonic() >= turn_deadline)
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
            # The check round's outcome. A reply that ran tools, failed or met a Stop is an ordinary round; any other one
            # takes the questioned message's place only if it says so, and otherwise leaves it as the turn's last.
            stands = False
            if check.active and not retried:
                ordinary = (
                    isinstance(held_done, Error)
                    or (is_refusal and no_content is not None)
                    or (interrupt is not None and interrupt.is_set())
                    or (assistant_msg is not None and any(isinstance(p, ToolCallPart) for p in assistant_msg.parts))
                )
                if not ordinary:
                    taken = None
                    if assistant_msg is not None:
                        taken = await judge_reply(assistant_msg, check.reply, response_format)
                    if taken is None:
                        stands = True
                    else:
                        assistant_msg, check.reply = taken
                if not stands:
                    for ev in check.release():
                        yield ev
            if stands:
                # The reply is logged as reasoning, not as a message. The held ``Done`` keeps the usage of the call it
                # ends, so this call's ``llm_call`` is marked ``no_done`` and the totals count it from there.
                for ev in pending:
                    if not isinstance(ev, Usage):
                        yield ev
                if assistant_msg is not None:
                    yield ReasoningDelta(index=0, text="\n\n" + message_text(assistant_msg))
                yield ExtendedEvent(extended=llm_call_event.extended.model_copy(update={"no_done": True}))
                if continuations_out is not None:
                    continuations_out.append(continuations_fired)
                if check.done is not None:
                    yield check.done
                if autonomous is None:
                    refuse_a_cut_result(check.done, assistant_msg or so_far(""), tool_round)
                return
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
                    # An error-only stream (an LLM connect failure) must fail the turn: the ERROR record yielded above
                    # is durable, but without this every caller reads an ordinary empty completion. A hard error is
                    # never retried.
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
                    retry_attempt += 1
                    continue
                # Empty stream with no error: the model produced nothing. The last attempt's events were delivered
                # above; without this the orchestrator would treat it as a quiet success and tight-loop the LLM, so log
                # enough to diagnose it.
                logger.warning(
                    "agent loop: LLM stream produced no assistant message; "
                    "ending turn without persisting (event_count=%d, error=%s)",
                    len(buffered), exc,
                )
                # A failure, not a quiet empty success: a reasoning model that burns its output thinking (the default
                # converter drops ReasoningDelta), or one that says nothing, must not leave the session looking healthy.
                # The failure exit stamps ``last_turn_error``.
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

            if will_continue_turn:
                # The check will ask about this message: its ``Done`` waits for the answer.
                check.hold(held_done)
            elif held_done is not None and not intercepted and capped_done is None:
                yield held_done

            if messages_out is not None:
                messages_out.append(assistant_msg)

            if isinstance(held_done, Error):
                # Partial content then error: ``output_to_message`` raises only on ZERO content, so a truncated message
                # would read as a complete answer. This is what fails the turn.
                raise TurnStreamFailure(
                    held_done,
                    partial_messages=[assistant_msg],
                    rounds_completed=tool_round,
                )
            # A good round: its events were delivered above. On to the tool
            # processing below.
            break
        if goes_on:
            continue
        cut_text, cut_done = "", None

        tool_calls = [
            p for p in assistant_msg.parts if isinstance(p, ToolCallPart)
        ]
        if not tool_calls:
            # The turn-continuation gate: with a ``turn_continuation_steps`` step left, the final message does not end
            # the turn yet; one more call in the SAME turn asks the model to justify the completion condition first (the
            # notice rides the outgoing prompt only). Caps, the deadline and a Stop still bound it (decided above).
            if will_continue_turn:
                continuations_fired += 1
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
            if cut and not out_of_room:
                if wall_capped_out is not None:
                    wall_capped_out.append(True)      # with room left, only the deadline ends a turn on a cut reply
            elif autonomous is None:
                refuse_a_cut_result(held_done, assistant_msg, tool_round)
            return

        # ``and not will_cap`` is DEFENSIVE ONLY and untested: nothing suspends between the decision above and this
        # check. It keeps the record and ``capped_out`` / ``interrupted_out`` in agreement if a suspension point is ever
        # added.
        if interrupt is not None and interrupt.is_set() and not will_cap:
            # A Stop that landed as the model finished: none of the round runs, and each call is answered so the history
            # stays valid. A call already STARTED is another matter (``_dispatch_tool_calls``).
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
            # These tool calls are already in ``messages_out`` and will be persisted. Left unanswered they make every
            # later request invalid (Anthropic and OpenAI reject a call with no result), so answer each with an error
            # result, yielded too so the durable log stays paired.
            for answer_event in _answer_undispatched(tool_calls, _TOOL_CAP_REFUSAL, messages_out):
                yield answer_event
            if capped_out is not None:
                capped_out.append(True)
            if capped_done is not None:
                yield capped_done
            return

        # A call with truncated or malformed argument JSON must NOT run on the adapter's ``{}``: the model gets an error
        # naming the parse failure. The Stop and cap branches above already answered the whole round, so only a round
        # about to dispatch reaches this filter.
        round_calls = list(tool_calls)  # the round's call order, for the merged tool message below
        # The call the limit cut is the round's last one. An adapter may still finish it, with arguments ``{}``: cut
        # before its first argument it reads as a call with none, cut later as a malformed one.
        last = tool_calls[-1]
        if isinstance(held_done, Done) and held_done.stop_reason == "max_tokens":
            written = "".join(e.arguments_delta for e in buffered if isinstance(e, ToolCallDelta) and e.id == last.id)
            if _arguments_invalid(last, buffered) or not (last.arguments or written.strip()):
                cut_calls.add(last.id)
        invalid_by_id = {
            call.id: ToolResultPart(
                id=call.id,
                output=(_INVALID_ARGS_REFUSAL if call.id not in cut_calls else CUT_CALL_REFUSAL),
                error=True,
            )
            for call in tool_calls
            if call.id in cut_calls or _arguments_invalid(call, buffered)
        }
        invalid_calls = [call for call in tool_calls if call.id in invalid_by_id]
        if invalid_calls:
            for answer_event in _answer_undispatched(
                invalid_calls, _INVALID_ARGS_REFUSAL, messages_out, results=invalid_by_id
            ):
                yield answer_event
            tool_calls = [call for call in tool_calls if call.id not in invalid_by_id]
            # A round whose calls are ALL malformed does not end the turn: the refusal asks the model to resend a
            # complete call, and the round already counts toward ``max_tool_turns``. The loop continues with an empty
            # batch.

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
            # A Stop that landed while the call that asks to wait was running would be dropped by parking: no Stop would
            # be offered, and a timer would later run the stopped work. So a park that waits on no human ends the turn
            # as a Stop, with the round answered; a park that asks a person still parks.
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
            # The refusals ride in the SAME tool message as the dispatched results (one message, call order), in the
            # history and the next prompt: every call is answered once, in order. A refusal only in ``messages_out``
            # left the next call with unanswered tool calls, which Anthropic and OpenAI chat reject.
            if messages_out is not None:
                # _answer_undispatched appended the refusals as their own tool message above. A completed batch replaces
                # it with the merged one; a round that PARKS never merges, so the separate message is what persists (the
                # resume's tool message holds only the dispatched answers).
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
    """Split a tool-call batch into ``(notifying, claimable)``, each in the original order.

    A notifying call is answered inline by the runner with a synthetic success, so it has nothing to park on and never
    becomes a ``ToolCallTask``, whatever ``tool_calls_as_claims`` says.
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
    """No call is the caller's own to answer."""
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
    """Dispatch tool calls and return the tool-role messages to feed back to the LLM.

    AuthRequiredError propagates; the manager turns other :class:`PrimerError` into ``ToolResultPart(error=True)``.
    In-process calls run one after another and ``interrupt`` is checked before each: once set, unstarted calls answer
    ``not run: stopped by user``; a running one is handled by :func:`primer.agent.stoppable_call.run_stoppable` (a park
    it raises leaves through the exception, see ``run_agent_turn``). The claims path has no per-call check.

    With ``tool_calls_as_claims_enabled``, claimable calls that may become jobs (:func:`_may_become_jobs`) and are worth
    it (:func:`primer.agent.job_plan.plan_jobs`: two may overlap and one changes something) go to
    :func:`_dispatch_as_claims`, which raises :class:`~primer.model.yield_.ToolWaitPark`. Otherwise the round runs in
    the turn; with the switch on, an all read-only round runs side by side.

    ``await_dispatch_barrier`` (graph only) is awaited once per batch before the in-process loop; the claims path awaits
    it inside :func:`_dispatch_as_claims`, never both.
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
            # Notifying: the runner answers the call with a synthetic success and keeps looping; the park machinery is
            # never entered.
            result_parts.append(
                await tool_manager.deliver_notifying(call, principal=principal)
            )
            continue
        try:
            if interrupt is None:
                rp = await tool_manager.execute(call, principal=principal)
            else:
                # Its own task, raced against the Stop (primer.agent.stoppable_call). None means the Stop fired and the
                # call has no result: it gets the "interrupted" answer. A call given up on is abandoned through its
                # CallScope (its and its subagents' later output is dropped), on the Stop path and on a hard Cancel.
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
            # Stamp where the call asked to wait, what had finished and which calls come after, as the exception leaves:
            # a Stop answers the round from these and a resume answers every call. The outermost batch stamps last, so a
            # nested yield carries the OUTER position.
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
    """Run a batch of calls that :meth:`ToolExecutionManager.is_parallel_safe` approved concurrently; answer in call
    order.

    Each call is its own task raced against the Stop like a serial one: finished calls keep their results and the
    cancelled ones get the same "interrupted" answer. A :class:`PrimerError` becomes that call's error result; anything
    else cancels the siblings and propagates. No call here can park.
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
    """Answer notifying calls inline, then park the claimable batch; never returns, always raises
    :class:`~primer.model.yield_.ToolWaitPark`.

    ``after`` and ``repeatable`` are per claimable call (:func:`primer.agent.job_plan.plan_jobs`, the read-only flag);
    the park carries them by scoped id. The notifying results ride on the exception's ``notifying_results``, so "every
    sibling ``ToolCallTask`` row" stays the one reassembly truth. ``resolve_scoped_call`` is called for EVERY call: a
    success proves its TOOL_CALL record is durable. ``await_dispatch_barrier`` is awaited once, before any call is
    resolved.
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
