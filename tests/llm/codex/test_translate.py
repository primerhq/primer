"""The app-server JSON-RPC line translator: events, denials and error classes.

Primer tool calls end the step (the kill is the answer to the held request);
every other server request (approvals, elicitation, user input) is denied at
once; turn errors classify onto primer exceptions RetryingLLM and the
reactive compaction can act on.
"""

from __future__ import annotations

import json

import pytest

from primer.common.context_overflow import is_context_overflow
from primer.llm.codex.translate import CodexStreamTranslator, classify_error
from primer.model.chat import (
    Done,
    Error,
    ReasoningDelta,
    TextDelta,
    ToolCallDelta,
    ToolCallEnd,
    ToolCallStart,
    Usage,
)
from primer.model.except_ import (
    AuthenticationError,
    BadRequestError,
    ProviderError,
    RateLimitError,
    TransientError,
)

ALIASES = {"a__x": "system__tool_a", "b__y": "system__tool_b"}


def _feed(translator: CodexStreamTranslator, *messages: dict) -> list:
    events = []
    for msg in messages:
        out, reply = translator.feed(msg)
        assert reply is None or isinstance(msg, dict)
        events.extend(out)
    return events


def test_agent_message_delta_is_text():
    tr = CodexStreamTranslator(ALIASES)
    events = _feed(tr, {"method": "item/agentMessage/delta", "params": {"delta": "Hel"}})
    assert events == [TextDelta(text="Hel", index=0)]
    assert not tr.done and not tr.kill_now


def test_reasoning_deltas_are_reasoning():
    tr = CodexStreamTranslator(ALIASES)
    events = _feed(
        tr,
        {"method": "item/reasoning/summaryTextDelta", "params": {"delta": "think..."}},
        {"method": "item/reasoning/textDelta", "params": {"delta": "more"}},
    )
    assert events == [
        ReasoningDelta(text="think...", index=0),
        ReasoningDelta(text="more", index=0),
    ]


def test_raw_function_call_items_then_completed_end_the_step_with_tool_use():
    tr = CodexStreamTranslator(ALIASES)
    events = _feed(
        tr,
        {"method": "rawResponseItem/completed", "params": {"item": {
            "type": "function_call", "id": "fc-1", "call_id": "call-1",
            "name": "a__x", "arguments": "{\"q\": 1}", "status": "completed",
        }}},
        {"method": "rawResponseItem/completed", "params": {"item": {
            "type": "function_call", "id": "fc-2", "call_id": "call-2",
            "name": "b__y", "arguments": "{\"r\": 2}", "status": "completed",
        }}},
        {"method": "rawResponse/completed", "params": {
            "usage": {"input_tokens": 100, "output_tokens": 20,
                      "cached_input_tokens": 5, "reasoning_output_tokens": 3},
        }},
    )
    assert [type(e) for e in events] == [
        ToolCallStart, ToolCallDelta, ToolCallEnd,
        ToolCallStart, ToolCallDelta, ToolCallEnd,
        Usage, Done,
    ]
    assert events[0] == ToolCallStart(id="call-1", name="system__tool_a", index=0)
    assert events[1].arguments_delta == "{\"q\": 1}"
    assert events[2] == ToolCallEnd(id="call-1", name="system__tool_a", arguments={"q": 1}, index=0)
    assert events[3].name == "system__tool_b"
    usage = events[6]
    assert usage == Usage(
        input_tokens=100, output_tokens=20, cached_input_tokens=5,
        reasoning_tokens=3, cumulative=False,
    )
    done = events[7]
    assert isinstance(done, Done) and done.stop_reason == "tool_use"
    assert tr.done and tr.kill_now
    assert (tr.tokens_in, tr.tokens_out) == (100, 20)


def test_text_after_a_primer_tool_call_is_suppressed():
    """The tool-call response IS the turn's output: text after it never streams."""
    tr = CodexStreamTranslator(ALIASES)
    _feed(tr, {"method": "rawResponseItem/completed", "params": {"item": {
        "type": "function_call", "id": "fc-1", "call_id": "call-1",
        "name": "a__x", "arguments": "{}", "status": "completed",
    }}})
    assert _feed(tr, {"method": "item/agentMessage/delta", "params": {"delta": "late"}}) == []


def test_duplicate_tool_calls_emit_once():
    tr = CodexStreamTranslator(ALIASES)
    item = {"method": "rawResponseItem/completed", "params": {"item": {
        "type": "function_call", "id": "fc-1", "call_id": "call-1",
        "name": "a__x", "arguments": "{}", "status": "completed",
    }}}
    first = _feed(tr, item)
    second = _feed(tr, item)
    assert len(first) == 3 and second == []


def test_echoed_input_function_call_is_ignored_and_camelcase_usage_parsed():
    """An echoed input item (no status, or an injected call_id) is never a
    tool call; the raw usage wire is camelCase and parses onto the Usage."""
    # (a) a function_call without status == "completed" is an echo: ignored
    tr = CodexStreamTranslator(ALIASES)
    events = _feed(tr, {"method": "rawResponseItem/completed", "params": {"item": {
        "type": "function_call", "id": "fc-1", "call_id": "call-1",
        "name": "a__x", "arguments": "{}",
    }}})
    assert events == []
    assert not tr.done and not tr.kill_now
    # (b) a completed function_call whose call_id is an injected one: ignored
    tr2 = CodexStreamTranslator(ALIASES, injected_call_ids=("call-1",))
    events = _feed(tr2, {"method": "rawResponseItem/completed", "params": {"item": {
        "type": "function_call", "id": "fc-1", "call_id": "call-1",
        "name": "a__x", "arguments": "{}", "status": "completed",
    }}})
    assert events == []
    assert not tr2.done and not tr2.kill_now
    # (c) camelCase usage parses onto the snake_case Usage fields
    tr3 = CodexStreamTranslator(ALIASES)
    events = _feed(tr3, {"method": "rawResponseItem/completed", "params": {"item": {
        "type": "function_call", "id": "fc-2", "call_id": "call-2",
        "name": "a__x", "arguments": "{}", "status": "completed",
    }}})
    events = _feed(tr3, {"method": "rawResponse/completed", "params": {
        "usage": {"inputTokens": 50, "outputTokens": 10,
                  "cachedInputTokens": 4, "reasoningOutputTokens": 2},
    }})
    assert events[0] == Usage(
        input_tokens=50, output_tokens=10, cached_input_tokens=4,
        reasoning_tokens=2, cumulative=False,
    )


def test_server_request_for_a_primer_tool_is_held_unanswered():
    tr = CodexStreamTranslator(ALIASES)
    events, reply = tr.feed({
        "jsonrpc": "2.0", "id": 7, "method": "item/tool/call",
        "params": {"tool": "a__x", "callId": "call-9", "arguments": {"q": 2}},
    })
    assert reply is None, "the held request must never be answered: the kill is the answer"
    assert [type(e) for e in events] == [ToolCallStart, ToolCallDelta, ToolCallEnd]
    assert events[0].name == "system__tool_a"
    assert events[2].arguments == {"q": 2}


def test_server_request_for_a_non_primer_tool_is_denied():
    tr = CodexStreamTranslator(ALIASES)
    events, reply = tr.feed({
        "jsonrpc": "2.0", "id": 8, "method": "item/tool/call",
        "params": {"tool": "request_user_input", "callId": "call-10", "arguments": {}},
    })
    assert events == []
    assert reply == {
        "jsonrpc": "2.0", "id": 8,
        "error": {"code": -32601, "message": "tool disabled"},
    }


@pytest.mark.parametrize("method", [
    "item/commandExecution/requestApproval",
    "item/fileChange/requestApproval",
    "item/tool/requestUserInput",
    "mcpServer/elicitation/request",
])
def test_native_approval_and_elicitation_requests_are_denied(method: str):
    tr = CodexStreamTranslator(ALIASES)
    events, reply = tr.feed({"jsonrpc": "2.0", "id": 9, "method": method, "params": {}})
    assert events == []
    assert reply == {
        "jsonrpc": "2.0", "id": 9,
        "error": {"code": -32601, "message": "native codex server request disabled by primer"},
    }


def test_primer_request_responses_are_ignored():
    tr = CodexStreamTranslator(ALIASES)
    events, reply = tr.feed({"jsonrpc": "2.0", "id": 1, "result": {"userAgent": "fake"}})
    assert events == [] and reply is None


def test_usage_rides_with_the_terminal_done():
    """thread/tokenUsage/updated is only recorded; the usage leaves with the turn's Done."""
    tr = CodexStreamTranslator(ALIASES)
    assert _feed(tr, {"method": "thread/tokenUsage/updated", "params": {
        "tokenUsage": {"last": {"input_tokens": 42, "output_tokens": 7}},
    }}) == []
    events = _feed(tr, {"method": "turn/completed", "params": {
        "turn": {"id": "t1", "status": "completed"},
    }})
    assert events == [
        Usage(input_tokens=42, output_tokens=7, cumulative=False),
        Done(stop_reason="stop", raw_reason="completed"),
    ]
    assert tr.done


def test_failed_turn_yields_a_classified_fatal_error():
    tr = CodexStreamTranslator(ALIASES)
    events = _feed(tr, {"method": "turn/completed", "params": {
        "turn": {"id": "t1", "status": "failed",
                 "error": {"codexErrorInfo": {"unauthorized": {}},
                           "message": "the operator is not logged in"}},
    }})
    assert len(events) == 1
    err = events[0]
    assert isinstance(err, Error) and err.fatal and err.code == "codex_not_authenticated"
    assert tr.done


def test_a_remembered_error_is_classified_by_the_last_error():
    tr = CodexStreamTranslator(ALIASES)
    _feed(tr, {"method": "error", "params": {"willRetry": False,
                                             "error": {"codexErrorInfo": {"rateLimitExceeded": {}}}}})
    assert isinstance(tr.classify_last_error(), RateLimitError)
    # willRetry errors are NOT remembered (the server is retrying on its own)
    tr2 = CodexStreamTranslator(ALIASES)
    _feed(tr2, {"method": "error", "params": {"willRetry": True,
                                              "error": {"codexErrorInfo": {"rateLimitExceeded": {}}}}})
    assert not isinstance(tr2.classify_last_error(), RateLimitError)


# ---- classify_error -----------------------------------------------------------


def test_classify_unauthorized():
    exc = classify_error({"codexErrorInfo": {"unauthorized": {}}, "message": "unauthorized"})
    assert isinstance(exc, AuthenticationError)
    assert exc.code == "codex_not_authenticated"


def test_classify_rate_limit():
    for key in ("rateLimitExceeded", "usageLimitExceeded"):
        exc = classify_error({"codexErrorInfo": {key: {}}, "message": "slow down"})
        assert isinstance(exc, RateLimitError), key
        assert exc.code == "codex_rate_limited"


def test_classify_transient():
    for key in ("serverOverloaded", "policyCapacityUnavailable", "internalServerError"):
        exc = classify_error({"codexErrorInfo": {key: {}}, "message": "busy"})
        assert isinstance(exc, TransientError), key
        assert exc.code == "codex_transient_error"


def test_classify_context_window_exceeded_is_an_overflow():
    exc = classify_error({"codexErrorInfo": {"contextWindowExceeded": {}}, "message": ""})
    assert isinstance(exc, BadRequestError)
    assert is_context_overflow(exc)


def test_classify_bad_request_and_fallback():
    exc = classify_error({"codexErrorInfo": {"modelNotFound": {}}, "message": "no such model"})
    assert isinstance(exc, BadRequestError) and exc.code == "codex_bad_request"
    exc = classify_error({"codexErrorInfo": {"mystery": {}}, "message": "boom"})
    assert isinstance(exc, ProviderError) and exc.code == "codex_turn_failed"


def test_classify_uses_the_codex_error_message():
    exc = classify_error({"codexErrorInfo": {"unauthorized": {}}, "message": "please log in"})
    assert exc.message == "please log in"
