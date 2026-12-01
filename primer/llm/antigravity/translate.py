"""Translate the agy CLI's stream-json stdout into primer stream events.

The CLI (``agy --agent primer-step --input-format stream-json --output-format
stream-json -p=``) writes one JSON event per line. Two event kinds matter:

* ``step_update`` -- the step's running state. An ``agent_response`` step
  carries ``text_delta`` fragments (the answer, streamed when there is no
  json schema, buffered when there is: the answer is emitted ONCE, at the
  result line, so a fenced model answer comes back as clean raw JSON); a
  ``tool`` step in the ``ACTIVE`` state is a tool call the CLI attempted
  (primer's own bridge tool through ``call_mcp_tool`` on server ``p``, or a
  tool listed under its alias) and becomes the
  ``ToolCallStart``/``ToolCallDelta``/``ToolCallEnd`` triple; every other
  tool (``manage_task``, ``list_resources``, ``read_resource``, an unknown
  server) is dropped -- primer's tool gate refused it inside the CLI.
* ``result`` -- the terminal line: its ``usage`` rides out with the answer
  (a saw-primer-tool result with zeroed usage keeps the step's real usage),
  its ``status`` decides: a non-``SUCCESS`` status with no primer tool call
  is a failing turn (a classified fatal ``Error``), everything else ends
  the step (``Done``: ``tool_use`` when a primer tool call was emitted,
  ``stop`` otherwise).

:class:`AntigravityStreamTranslator.classify_last_error` maps the failed
turn onto a primer EXCEPTION before the first event, so the adapter raises
it where :func:`primer.llm._failure.describe_failure` rewrites the message
(RetryingLLM then retries transient or rate-limit failures and the reactive
compaction sees a context overflow).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from primer.common.context_overflow import _message_says_overflow
from primer.model.chat import (
    Done,
    Error,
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

#: An outer markdown code fence (a "```json" block or a plain "```" block)
#: the model may wrap a json_schema answer in despite the directive against it.
_FENCE_RE = re.compile(r"\A\s*```(?:json)?[ \t]*\r?\n?(.*?)\r?\n?[ \t]*```\s*\Z", re.DOTALL)

#: The substrings (lowercase) of a failed result that mean "not authenticated".
_AUTH_NEEDLES: tuple[str, ...] = (
    "authentication required",
    "not logged in",
    "auth_revoked",
    "unauthenticated",
    "sign in",
    "401",
)

#: The substrings (lowercase) of a failed result that mean "rate or quota".
_RATE_NEEDLES: tuple[str, ...] = (
    "429",
    "rate limit",
    "quota",
    "resource_exhausted",
    "exhausted",
)

#: The substrings (lowercase) of a failed result that mean "upstream blip".
_TRANSIENT_NEEDLES: tuple[str, ...] = (
    "502",
    "503",
    "504",
    "overloaded",
    "unavailable",
    "timed out",
    "print_timeout",
    "connection",
)

#: The substrings (lowercase) of a failed result that mean "bad request".
_BAD_REQUEST_NEEDLES: tuple[str, ...] = (
    "unknown model",
    "invalid",
    "not found",
    "bad request",
    "400",
)


def classify_error(message: str, *, finished_reason: str | None = None) -> PrimerError:
    """A failed agy turn onto a primer exception CLASS and ``code``.

    Inspects ``message`` (case-insensitive) and ``finished_reason``:

    * authentication wording (or a 401) -> :class:`AuthenticationError`
      (``antigravity_not_authenticated``);
    * rate/quota wording (or a 429) -> :class:`RateLimitError`
      (``antigravity_rate_limited``);
    * a message that says overflow -> :class:`BadRequestError`
      (``bad_request``: the message is the one the reactive compaction
      reads);
    * upstream wording (502/503/504, overloaded, timed out, connection,
      ``print_timeout``) -> :class:`TransientError`
      (``antigravity_transient_error``);
    * invalid-request wording (unknown model, not found, 400) ->
      :class:`BadRequestError` (``antigravity_bad_request``);
    * anything else -> :class:`ProviderError` (``antigravity_turn_failed``).
    """
    haystack = " ".join(
        part for part in (message or "", finished_reason or "") if part
    ).lower()
    if any(needle in haystack for needle in _AUTH_NEEDLES):
        return AuthenticationError(
            message or "agy CLI not authenticated",
            code="antigravity_not_authenticated",
        )
    if any(needle in haystack for needle in _RATE_NEEDLES):
        return RateLimitError(
            message or "agy rate or quota limit exceeded",
            code="antigravity_rate_limited",
        )
    if _message_says_overflow(message):
        return BadRequestError(
            message or "context_length_exceeded: prompt exceeds model context window",
            code="bad_request",
        )
    if any(needle in haystack for needle in _TRANSIENT_NEEDLES):
        return TransientError(
            message or "agy upstream transient failure",
            code="antigravity_transient_error",
        )
    if any(needle in haystack for needle in _BAD_REQUEST_NEEDLES):
        return BadRequestError(
            message or "agy bad request", code="antigravity_bad_request"
        )
    return ProviderError(message or "agy turn failed", code="antigravity_turn_failed")


def _strip_json_fence(text: str) -> str:
    """The raw JSON of ``text``: an outer markdown code fence (a ```json block
    or a plain ``` block) is stripped, so a json_schema answer comes back as
    clean raw JSON with no fences. Text without a fence is returned trimmed."""
    match = _FENCE_RE.match(text)
    if match is not None:
        return match.group(1).strip()
    return text.strip()


def _nonneg_int(value: Any) -> int | None:
    """A non-negative integer usage field, or None (a bool is not a count)."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _usage_from(usage: Any) -> Usage | None:
    """The token usage of a ``step_update``/``result`` payload, or None when
    it is not a usable dict (the step then keeps its earlier usage).

    The wire is snake_case: ``input_tokens``, ``output_tokens``,
    ``cache_read_tokens`` (the cached input) and ``thinking_tokens`` (the
    reasoning tokens). One fresh CLI process per step yields per-step
    counts: ``cumulative`` is always ``False`` (the session tracker adds
    each step's tokens)."""
    if not isinstance(usage, dict):
        return None
    try:
        return Usage(
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            cached_input_tokens=_nonneg_int(usage.get("cache_read_tokens")),
            reasoning_tokens=_nonneg_int(usage.get("thinking_tokens")),
            cumulative=False,
        )
    except (TypeError, ValueError):
        return None


class AntigravityStreamTranslator:
    """Stateful line-by-line translator for one agy step's stdout.

    ``aliases`` maps a wire tool name (the alias the step's tools are listed
    under, and the ``ToolName`` the model is told to call) back to the
    scoped Primer tool id; a call under any other name (``manage_task``,
    ``list_resources``, ``read_resource``, an unknown server) is not a
    Primer tool and is dropped (primer's tool gate refused it inside the
    CLI either way). ``has_json_schema`` (a ``--json-schema`` step) buffers
    the answer text instead of streaming it: the answer is emitted once, at
    the result line, as the CLI's ``structured_output`` when populated, else
    the fence-stripped buffered text.
    """

    def __init__(
        self,
        aliases: Mapping[str, str],
        *,
        has_json_schema: bool = False,
    ) -> None:
        self._aliases: dict[str, str] = dict(aliases)
        self._has_json_schema = has_json_schema
        # (step_index, alias, arguments-json) keys of tool calls already
        # emitted: only an INTEGER step_index dedups, so a duplicate ACTIVE
        # broadcast of the exact same trajectory step is ignored while two
        # parallel calls (even with step_index=None, or the same tool with
        # different arguments) both emit, each with its own call id
        self._emitted_calls: set[tuple[int, str, str]] = set()
        # per (conversation, step_index) call counter: parallel calls in one
        # step get distinct deterministic call ids
        self._call_counts: dict[tuple[str, int], int] = {}
        # a Primer tool call was emitted this step (text after it is part of
        # the tool-call output, never a second answer)
        self._saw_primer_tool = False
        # the buffered answer text of a json_schema step (emitted once, at
        # the result line)
        self._schema_text_buf: list[str] = []
        self._last_usage: Usage | None = None
        # (message, finished_reason) of the failed turn, or None
        self._last_error: tuple[str, Any] | None = None
        self._done = False

    @property
    def done(self) -> bool:
        """A terminal event (``Done`` or a failing-turn ``Error``) was produced."""
        return self._done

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
        if self._last_error is not None:
            message, finished_reason = self._last_error
            return classify_error(str(message), finished_reason=finished_reason)
        return ProviderError(
            "the agy CLI failed without details", code="antigravity_turn_failed"
        )

    def feed(self, msg: dict[str, Any]) -> list[StreamEvent]:
        """Translate one stdout event. Unknown events produce nothing."""
        if not isinstance(msg, dict):
            return []
        event = msg.get("event")
        if event == "step_update":
            return self._step_update(msg.get("step_update") or {})
        if event == "result":
            return self._result(msg.get("result") or {})
        return []

    def _step_update(self, su: dict[str, Any]) -> list[StreamEvent]:
        usage = su.get("usage")
        if isinstance(usage, dict):
            parsed = _usage_from(usage)
            if parsed is not None:
                self._last_usage = parsed
        step_type = su.get("step_type")
        if step_type == "agent_response":
            delta = su.get("text_delta")
            if delta and not self._saw_primer_tool:
                if not self._has_json_schema:
                    return [TextDelta(text=str(delta), index=0)]
                # A json_schema step buffers the answer: it is emitted once,
                # at the result line, so a fenced model answer comes back as
                # clean raw JSON. The CLI's stream-json carries the FULL text
                # of each agent_response step (a re-broadcast, never an
                # incremental delta), and a --json-schema step whose internal
                # validation loop runs several turns broadcasts EVERY
                # attempt: only the LAST step's text is the answer, so
                # replace the buffer instead of appending it (the append
                # concatenated the attempts into invalid JSON on a real
                # agy run).
                self._schema_text_buf = [str(delta)]
            return []
        if step_type == "tool" and su.get("state") == "ACTIVE":
            return self._tool_step(su)
        return []

    def _tool_step(self, su: dict[str, Any]) -> list[StreamEvent]:
        ti = su.get("tool_info") or {}
        tname = str(ti.get("name") or su.get("tool_name") or "")
        params = ti.get("parameters")
        if (
            tname == "call_mcp_tool"
            and isinstance(params, dict)
            and params.get("ServerName") == "p"
            and str(params.get("ToolName") or "") in self._aliases
        ):
            # The bridge's own call tool: the real tool is the ToolName,
            # the real arguments are the Arguments object.
            raw_alias = str(params["ToolName"])
            raw_args = (
                params.get("Arguments")
                if isinstance(params.get("Arguments"), dict)
                else {}
            )
        elif tname in self._aliases and isinstance(params, dict):
            # A direct call under the alias (the CLI skipped the MCP
            # wrapper): the parameters are the arguments.
            raw_alias = tname
            raw_args = params
        else:
            # Not a Primer tool (manage_task, list_resources,
            # read_resource, an unknown server): the gate refused it
            # inside the CLI; nothing to emit.
            return []
        step_index = su.get("step_index")
        if isinstance(step_index, int) and not isinstance(step_index, bool):
            key = (step_index, raw_alias, json.dumps(raw_args, sort_keys=True))
            if key in self._emitted_calls:
                return []  # a duplicate broadcast of the exact same step
            self._emitted_calls.add(key)
        # No integer step_index (None, a bool, ...): never dedup; parallel
        # calls under it (same tool, different arguments, ...) all emit.
        self._saw_primer_tool = True
        step_idx = (
            step_index
            if isinstance(step_index, int) and not isinstance(step_index, bool)
            else 0
        )
        conv_short = str(su.get("conversation_id") or "c")[:8] or "c"
        count_key = (conv_short, step_idx)
        count = self._call_counts.get(count_key, 0)
        self._call_counts[count_key] = count + 1
        call_id = (
            f"call_ag_{conv_short}_{step_idx}"
            if count == 0
            else f"call_ag_{conv_short}_{step_idx}_{count}"
        )
        scoped = self._aliases[raw_alias]
        return [
            ToolCallStart(id=call_id, name=scoped, index=0),
            ToolCallDelta(
                id=call_id,
                arguments_delta=json.dumps(raw_args, ensure_ascii=False),
                index=0,
            ),
            ToolCallEnd(id=call_id, name=scoped, arguments=raw_args, index=0),
        ]

    def _result(self, res: dict[str, Any]) -> list[StreamEvent]:
        usage = res.get("usage")
        if isinstance(usage, dict):
            parsed = _usage_from(usage)
            if parsed is not None:
                if self._saw_primer_tool:
                    # The result of a tool round may carry ZEROED usage;
                    # only a real count replaces the step's own.
                    if parsed.input_tokens > 0:
                        self._last_usage = parsed
                else:
                    self._last_usage = parsed
        status = str(res.get("status") or "")
        if status != "SUCCESS" and not self._saw_primer_tool:
            # A failing turn (no primer tool call made it a success):
            # remember the error, classify it and end the step with the
            # classified fatal Error.
            self._last_error = (
                str(res.get("error") or res.get("finished_reason") or "agy turn failed"),
                res.get("finished_reason"),
            )
            self._done = True
            classified = self.classify_last_error()
            return [Error(fatal=True, code=classified.code, message=classified.message)]
        self._done = True
        events: list[StreamEvent] = []
        if self._has_json_schema and not self._saw_primer_tool:
            if "structured_output" in res and res["structured_output"] is not None:
                # The CLI's validated answer: emit it as the one TextDelta.
                events.append(
                    TextDelta(
                        text=json.dumps(res["structured_output"], ensure_ascii=False),
                        index=0,
                    )
                )
            else:
                cleaned = _strip_json_fence(
                    "".join(self._schema_text_buf or [str(res.get("response") or "")])
                )
                if cleaned:
                    events.append(TextDelta(text=cleaned, index=0))
        if self._last_usage is not None:
            events.append(self._last_usage)
        stop_reason = "tool_use" if self._saw_primer_tool else "stop"
        raw_reason = (
            "tool_calls"
            if self._saw_primer_tool
            else str(res.get("finished_reason") or status or "SUCCESS")
        )
        events.append(Done(stop_reason=stop_reason, raw_reason=raw_reason))
        return events
