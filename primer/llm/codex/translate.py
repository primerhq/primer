"""Translate the codex app-server's JSON-RPC stdout into primer stream events.

The app-server (``codex app-server --listen stdio://``) writes one JSON-RPC
message per line: responses to primer's own requests, SERVER REQUESTS
(``item/tool/call`` for a tool the app-server wants to run, approval and
elicitation requests primer refuses outright) and NOTIFICATIONS. This module
turns one step's messages into primer's ``StreamEvent``s and, for every
server request, the JSON-RPC line the adapter must answer with:

* ``item/tool/call`` for a Primer tool -> ``ToolCallStart``/``ToolCallDelta``/
  ``ToolCallEnd`` (the scoped id, the arguments whole); for anything else the
  app-server offers (its own ``shell``-less built-ins) the request is DENIED
  (an error response: primer owns tool execution and there is no approval
  surface to park it on). The Primer-tool request is deliberately held
  UNANSWERED: the adapter kills the process group the moment the step ends,
  and a killed app-server never receives the (meaningless, now) answer.
* every other server request (``item/commandExecution/requestApproval``,
  ``item/fileChange/requestApproval``, ``item/tool/requestUserInput``,
  ``mcpServer/elicitation/request``, ...) -> denied at once.
* ``item/agentMessage/delta`` -> ``TextDelta`` (suppressed after a Primer
  tool call: the tool-call response IS the turn's output).
* ``item/reasoning/summaryTextDelta`` / ``item/reasoning/textDelta`` ->
  ``ReasoningDelta``.
* ``rawResponseItem/completed`` with a ``function_call`` item -> the same
  tool-call events (the raw-event path; the alias map keeps the scoped id).
  Only model-generated items qualify: the app-server echoes EVERY input item
  (the ``thread/inject_items`` history included) at the turn's start, and an
  echo (no ``"status": "completed"``, a ``call_id`` already on the thread)
  is never re-emitted and never ends the step.
* ``rawResponse/completed`` -> the ``Usage``; after a Primer tool call the
  step is over: ``Done(stop_reason="tool_use")`` and ``kill_now`` (the
  adapter ends the step, the kill is the answer to the held request).
* ``thread/tokenUsage/updated`` -> the ``Usage`` (the running total).
* ``error`` (without ``willRetry``) is remembered for the turn's failure.
* ``turn/completed`` -> ``Done`` for a completed turn; a failed turn (or a
  remembered error) is a fatal ``Error`` classified by
  :func:`classify_error` (and :meth:`CodexStreamTranslator.classify_last_error`
  maps the same failure onto a primer EXCEPTION before the first event, so
  RetryingLLM can retry a transient or rate-limit failure and the reactive
  compaction sees a context overflow).
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from typing import Any

from primer.common.context_overflow import _message_says_overflow
from primer.model.chat import (
    Done,
    Error,
    ReasoningDelta,
    StreamEvent,
    TextDelta,
    ToolCallDelta,
    ToolCallEnd,
    ToolCallStart,
    Usage,
)
from primer.model.except_ import (
    AuthenticationError,
    BadRequestError,
    PrimerError,
    ProviderError,
    RateLimitError,
    TransientError,
)


def _nonneg_int(value: Any) -> int | None:
    """A non-negative integer usage field, or None (a bool is not a count)."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _usage_from(usage: Any) -> Usage | None:
    """The token usage of a ``rawResponse``/``tokenUsage`` payload, or None
    when it is not a usable dict (the step then carries no usage event).

    The wire is camelCase (``inputTokens``, ``outputTokens``,
    ``cachedInputTokens``, ``reasoningOutputTokens``); the snake_case keys
    are the fallback. One fresh app-server process per step yields exactly
    one usage at the step's end: ``cumulative`` is always ``False`` (the
    session tracker adds each step's tokens)."""
    if not isinstance(usage, dict):
        return None
    try:
        in_tok = usage.get("inputTokens") if "inputTokens" in usage else usage.get("input_tokens")
        out_tok = (
            usage.get("outputTokens") if "outputTokens" in usage else usage.get("output_tokens")
        )
        cached = (
            usage.get("cachedInputTokens")
            if "cachedInputTokens" in usage
            else usage.get("cached_input_tokens")
        )
        reasoning = (
            usage.get("reasoningOutputTokens")
            if "reasoningOutputTokens" in usage
            else usage.get("reasoning_output_tokens")
        )
        return Usage(
            input_tokens=int(in_tok or 0),
            output_tokens=int(out_tok or 0),
            cached_input_tokens=_nonneg_int(cached),
            reasoning_tokens=_nonneg_int(reasoning),
            cumulative=False,
        )
    except (TypeError, ValueError):
        return None


def _error_message(err_obj: Any, codex_info: dict[str, Any]) -> str:
    """The first readable message of a turn error: the ``codexErrorInfo``
    one, else the top-level ``message`` (an empty string when neither is
    readable text)."""
    for value in (codex_info.get("message"), err_obj.get("message") if isinstance(err_obj, dict) else None):
        if isinstance(value, str) and value:
            return value
    return ""


def classify_error(err_obj: Any) -> PrimerError:
    """A codex turn error onto a primer exception CLASS and ``code``.

    Inspects the ``codexErrorInfo`` variant keys and the error message:

    * ``unauthorized`` -> :class:`AuthenticationError`
      (``codex_not_authenticated``);
    * ``rateLimitExceeded`` / ``usageLimitExceeded`` -> :class:`RateLimitError`
      (``codex_rate_limited``);
    * ``serverOverloaded`` / ``policyCapacityUnavailable`` /
      ``internalServerError`` / an ``httpConnectionFailed`` dict ->
      :class:`TransientError` (``codex_transient_error``);
    * ``contextWindowExceeded`` or a message that says overflow ->
      :class:`BadRequestError` (``bad_request``: the message is the one the
      reactive compaction reads);
    * ``modelNotFound`` / ``badRequest`` -> :class:`BadRequestError`
      (``codex_bad_request``);
    * anything else -> :class:`ProviderError` (``codex_turn_failed``).
    """
    info = err_obj if isinstance(err_obj, dict) else {}
    codex_info = info.get("codexErrorInfo")
    if not isinstance(codex_info, dict):
        # The turn error IS the codexErrorInfo (or is not a dict at all).
        codex_info = info
    message = _error_message(info, codex_info)
    if "unauthorized" in codex_info:
        return AuthenticationError(
            message or "codex CLI not authenticated", code="codex_not_authenticated"
        )
    if "rateLimitExceeded" in codex_info or "usageLimitExceeded" in codex_info:
        return RateLimitError(
            message or "codex rate or usage limit exceeded", code="codex_rate_limited"
        )
    if (
        "serverOverloaded" in codex_info
        or "policyCapacityUnavailable" in codex_info
        or "internalServerError" in codex_info
        or "httpConnectionFailed" in codex_info
    ):
        return TransientError(
            message or "codex upstream transient failure", code="codex_transient_error"
        )
    if "contextWindowExceeded" in codex_info or _message_says_overflow(message):
        return BadRequestError(
            message
            or "context_length_exceeded: prompt exceeds model context window",
            code="bad_request",
        )
    if "modelNotFound" in codex_info or "badRequest" in codex_info:
        return BadRequestError(message or "codex bad request", code="codex_bad_request")
    return ProviderError(message or "codex turn failed", code="codex_turn_failed")


class CodexStreamTranslator:
    """Stateful line-by-line translator for one app-server step's stdout.

    ``aliases`` maps a wire tool name (the alias the app-server is shown)
    back to the scoped Primer tool id; a call under any other name is not a
    Primer tool and is denied. ``injected_call_ids`` are the ``call_id``s of
    the historical ``function_call`` items that rode on
    ``thread/inject_items``: the app-server echoes them at the turn's start
    (``rawResponseItem/completed``) and they must never be re-emitted as new
    tool calls.
    """

    def __init__(
        self,
        aliases: Mapping[str, str],
        *,
        injected_call_ids: Collection[str] = (),
    ) -> None:
        self._aliases: dict[str, str] = dict(aliases)
        self._injected_calls: frozenset[str] = frozenset(injected_call_ids)
        # call ids whose ToolCall events already went out (a call is emitted
        # once, whichever path reports it first)
        self._emitted_calls: set[str] = set()
        # a Primer tool call was emitted this step (text after it is part of
        # the tool-call output, never a second answer)
        self._saw_primer_tool = False
        self._last_usage: Usage | None = None
        self._last_error_notif: Any = None
        self._turn_error: Any = None
        self._done = False
        self._kill_now = False

    @property
    def done(self) -> bool:
        """A terminal event (``Done`` or a failing-turn ``Error``) was produced."""
        return self._done

    @property
    def kill_now(self) -> bool:
        """A Primer tool call ended the step: primer reads the pending call
        from the stream and kills the app-server (the kill is the answer to
        the deliberately-held request)."""
        return self._kill_now

    @property
    def tokens_in(self) -> int:
        """The input tokens of the latest usage (0 before any)."""
        return self._last_usage.input_tokens if self._last_usage is not None else 0

    @property
    def tokens_out(self) -> int:
        """The output tokens of the latest usage (0 before any)."""
        return self._last_usage.output_tokens if self._last_usage is not None else 0

    def classify_last_error(self) -> PrimerError:
        """The failed turn's classified exception (a generic
        :class:`ProviderError` when no error payload was recorded): the
        adapter raises it BEFORE the first event, where
        :func:`primer.llm._failure.describe_failure` rewrites the message."""
        if self._turn_error is not None:
            return classify_error(self._turn_error)
        if self._last_error_notif is not None:
            return classify_error(self._last_error_notif)
        return ProviderError(
            "the codex app-server failed without details", code="codex_turn_failed"
        )

    def feed(
        self, msg: dict[str, Any]
    ) -> tuple[list[StreamEvent], dict[str, Any] | None]:
        """Translate one stdout message.

        Returns ``(events_to_yield, jsonrpc_reply_to_send_or_None)``. Primer's
        own responses are ignored; a server request gets a reply (the denial,
        or nothing for a Primer tool call the step holds); a notification
        produces the events.
        """
        if not isinstance(msg, dict):
            return [], None
        has_id = "id" in msg
        has_method = "method" in msg
        if has_id and not has_method:
            return [], None  # the app-server's answer to primer's request
        if has_method and has_id:
            return self._server_request(msg)
        if has_method:
            return self._notification(str(msg.get("method") or ""), msg.get("params") or {})
        return [], None

    def _tool_call_events(self, call_id: str, raw_name: Any, arguments: dict[str, Any]) -> list[StreamEvent]:
        """The three tool-call events for one Primer call (the scoped id,
        the arguments whole, emitted under ``call_id``)."""
        scoped = self._aliases[str(raw_name)]
        return [
            ToolCallStart(id=call_id, name=scoped, index=0),
            ToolCallDelta(
                id=call_id, arguments_delta=json.dumps(arguments, ensure_ascii=False), index=0
            ),
            ToolCallEnd(id=call_id, name=scoped, arguments=arguments, index=0),
        ]

    def _server_request(self, msg: dict[str, Any]) -> tuple[list[StreamEvent], dict[str, Any] | None]:
        method = msg.get("method")
        if method != "item/tool/call":
            # The approval, elicitation and user-input surfaces are refused
            # at once: primer owns tool execution and the step has no one to
            # answer a parked request.
            return [], {
                "jsonrpc": "2.0",
                "id": msg.get("id"),
                "error": {
                    "code": -32601,
                    "message": "native codex server request disabled by primer",
                },
            }
        params = msg.get("params") or {}
        raw_tool = str(params.get("tool") or "")
        if raw_tool not in self._aliases:
            # Not a Primer tool (the app-server's own built-in, e.g.
            # request_user_input): deny it; the model never sees a tool it
            # cannot get an answer to.
            return [], {
                "jsonrpc": "2.0",
                "id": msg.get("id"),
                "error": {"code": -32601, "message": "tool disabled"},
            }
        call_id = str(params.get("callId") or "")
        if call_id and call_id in self._injected_calls:
            # Defensive: an echoed historical call (already on the thread's
            # inject items) is not a new request and must not end the step.
            return [], None
        args = params.get("arguments")
        if call_id and call_id not in self._emitted_calls and isinstance(args, dict):
            self._emitted_calls.add(call_id)
            self._saw_primer_tool = True
            # The request is deliberately left UNANSWERED: the tool-call
            # events are the answer primer needs, and the step ends (the kill
            # is what the app-server gets).
            return self._tool_call_events(call_id, raw_tool, args), None
        return [], None  # a duplicate or malformed call: nothing to emit, nothing owed

    def _notification(self, method: str, params: dict[str, Any]) -> tuple[list[StreamEvent], dict[str, Any] | None]:
        if method == "item/agentMessage/delta":
            delta = params.get("delta")
            if not self._saw_primer_tool and delta:
                return [TextDelta(text=str(delta), index=0)], None
            return [], None
        if method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
            delta = params.get("delta")
            if delta:
                return [ReasoningDelta(text=str(delta), index=0)], None
            return [], None
        if method == "rawResponseItem/completed":
            return self._raw_response_item(params.get("item") or {}), None
        if method == "rawResponse/completed":
            return self._raw_response(params)
        if method == "thread/tokenUsage/updated":
            # Recorded only: the usage leaves with the terminal event (a live
            # usage would make a pre-event failure look like a mid-stream one).
            usage = _usage_from((params.get("tokenUsage") or {}).get("last"))
            if usage is not None:
                self._last_usage = usage
            return [], None
        if method == "error":
            if not params.get("willRetry"):
                self._last_error_notif = params.get("error")
            return [], None
        if method == "turn/completed":
            return self._turn_completed(params)
        return [], None

    def _raw_response_item(self, item: dict[str, Any]) -> list[StreamEvent]:
        if item.get("type") != "function_call":
            return []
        raw_name = str(item.get("name") or "")
        if raw_name not in self._aliases:
            return []
        call_id = str(item.get("call_id") or item.get("id") or "")
        if call_id in self._injected_calls or item.get("status") != "completed":
            # The app-server echoes every input item (the inject_items
            # history included) as a raw event at the turn's start, before
            # the model answers: an echoed historical call (no
            # "status": "completed", a call_id already on the thread) is
            # not a new call -- never re-emitted, never a step ender. Only
            # the model's own items carry "status": "completed" and a fresh
            # call_id.
            return []
        raw_args = item.get("arguments") or "{}"
        parsed = raw_args
        if isinstance(raw_args, str):
            try:
                parsed = json.loads(raw_args)
            except ValueError:
                parsed = raw_args  # unparseable: not a tool call primer can execute
        if call_id and call_id not in self._emitted_calls and isinstance(parsed, dict):
            self._emitted_calls.add(call_id)
            self._saw_primer_tool = True
            # The arguments ride as the RAW string the raw event carried, so
            # the concatenated deltas parse back to what the app-server sent.
            raw_str = raw_args if isinstance(raw_args, str) else json.dumps(parsed, ensure_ascii=False)
            scoped = self._aliases[raw_name]
            return [
                ToolCallStart(id=call_id, name=scoped, index=0),
                ToolCallDelta(id=call_id, arguments_delta=raw_str, index=0),
                ToolCallEnd(id=call_id, name=scoped, arguments=parsed, index=0),
            ]
        return []

    def _raw_response(self, params: dict[str, Any]) -> tuple[list[StreamEvent], dict[str, Any] | None]:
        usage = _usage_from(params.get("usage"))
        if usage is not None:
            self._last_usage = usage
        if self._saw_primer_tool and not self._done:
            # The Primer tool call ends the step: the app-server would keep
            # the turn open waiting for primer's answer, so the adapter
            # yields Done and kills the group (kill_now).
            self._done = True
            self._kill_now = True
            events = ([self._last_usage] if self._last_usage is not None else [])
            events.append(Done(stop_reason="tool_use", raw_reason="tool_calls"))
            return events, None
        return [], None  # a text response: the usage rides with the turn's Done

    def _turn_completed(self, params: dict[str, Any]) -> tuple[list[StreamEvent], dict[str, Any] | None]:
        if self._done:
            return [], None
        turn = params.get("turn") or {}
        status = turn.get("status")
        err_obj = turn.get("error") or self._last_error_notif
        if status == "failed" or err_obj:
            self._done = True
            self._turn_error = err_obj
            classified = classify_error(err_obj)
            return ([Error(fatal=True, code=classified.code, message=classified.message)], None)
        self._done = True
        events = ([self._last_usage] if self._last_usage is not None else [])
        events.append(Done(stop_reason="stop", raw_reason=str(status or "completed")))
        return events, None
