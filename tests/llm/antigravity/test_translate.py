"""The agy stream-json line translator: events, dedup and error classes.

``call_mcp_tool`` on server ``p`` (and direct alias calls) expand onto the
``ToolCallStart``/``ToolCallDelta``/``ToolCallEnd`` triple; every other tool
(``manage_task``, ``list_resources``, ``read_resource``, a wrong server) is
not a Primer tool and is dropped; a non-``SUCCESS`` result with no primer
tool call is a failing turn and rides out as a classified fatal
``Error`` BEFORE the first event (the adapter raises it there, where
RetryingLLM and the reactive compaction act).
"""

from __future__ import annotations

import json

import pytest

from primer.common.context_overflow import is_context_overflow
from primer.llm.antigravity.translate import (
    AntigravityStreamTranslator,
    _strip_json_fence,
    classify_error,
)
from primer.model.chat import (
    Done,
    Error,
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


def _feed(tr: AntigravityStreamTranslator, *messages: dict) -> list:
    events = []
    for msg in messages:
        events.extend(tr.feed(msg))
    return events


def _mcp_tool_step(
    tool_name: str, arguments: dict, *, step_index: int | None = 1,
    conversation_id: str = "conv-1", server: str = "p",
) -> dict:
    return {
        "event": "step_update",
        "step_update": {
            "conversation_id": conversation_id,
            "step_index": step_index,
            "step_type": "tool",
            "state": "ACTIVE",
            "tool_info": {
                "name": "call_mcp_tool",
                "parameters": {
                    "ServerName": server,
                    "ToolName": tool_name,
                    "Arguments": arguments,
                },
            },
        },
    }


def _result(status: str = "SUCCESS", *, usage: dict | None = None, finished_reason: str | None = None) -> dict:
    return {
        "event": "result",
        "result": {
            "conversation_id": "conv-1",
            "status": status,
            "finished_reason": finished_reason or "STOP",
            "usage": usage if usage is not None else {"input_tokens": 11, "output_tokens": 7},
        },
    }


# ---- text streaming -------------------------------------------------------------


def test_text_deltas_stream_with_their_usage_and_done():
    tr = AntigravityStreamTranslator(ALIASES)
    events = _feed(
        tr,
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-1",
                "step_index": 1,
                "step_type": "agent_response",
                "state": "ACTIVE",
                "text_delta": "Hel",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": 2,
                    "cache_read_tokens": 4,
                    "thinking_tokens": 3,
                },
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "conversation_id": "conv-1",
                "step_index": 1,
                "step_type": "agent_response",
                "state": "ACTIVE",
                "text_delta": "lo world",
            },
        },
    )
    assert events == [
        TextDelta(text="Hel", index=0),
        TextDelta(text="lo world", index=0),
    ]
    assert not tr.done
    events = _feed(
        tr,
        _result(usage={
            "input_tokens": 10,
            "output_tokens": 12,
            "cache_read_tokens": 4,
            "thinking_tokens": 3,
        }),
    )
    assert events == [
        Usage(
            input_tokens=10,
            output_tokens= 12,
            cached_input_tokens=4,
            reasoning_tokens=3,
            cumulative=False,
        ),
        Done(stop_reason="stop", raw_reason="STOP"),
    ], "the wire's cache_read_tokens/thinking_tokens land on cached_input/reasoning"
    assert tr.done
    assert (tr.tokens_in, tr.tokens_out) == (10, 12)


def test_usage_is_per_step_never_cumulative():
    tr = AntigravityStreamTranslator(ALIASES)
    _feed(tr, {
        "event": "step_update",
        "step_update": {
            "step_index": 1, "step_type": "agent_response", "state": "ACTIVE",
            "usage": {"input_tokens": 5, "output_tokens": 1},
        },
    })
    events = _feed(tr, _result(usage={"input_tokens": 5, "output_tokens": 6}))
    usage = events[0]
    assert isinstance(usage, Usage) and usage.cumulative is False


def test_text_after_a_primer_tool_call_is_suppressed():
    """The tool-call round IS the turn's output: text after it never streams."""
    tr = AntigravityStreamTranslator(ALIASES)
    _feed(tr, _mcp_tool_step("a__x", {"path": "x"}))
    assert _feed(tr, {
        "event": "step_update",
        "step_update": {
            "step_index": 1, "step_type": "agent_response",
            "state": "ACTIVE", "text_delta": "late",
        },
    }) == []


def test_unknown_events_and_non_dict_lines_produce_nothing():
    tr = AntigravityStreamTranslator(ALIASES)
    assert tr.feed({"event": "noise"}) == []
    assert tr.feed({}) == []


# ---- tool calls -------------------------------------------------------------------


def test_single_mcp_tool_call_expands_and_ends_with_tool_use():
    tr = AntigravityStreamTranslator(ALIASES)
    events = _feed(tr, _mcp_tool_step("a__x", {"path": "x"}), _result())
    assert [type(e) for e in events] == [
        ToolCallStart, ToolCallDelta, ToolCallEnd, Usage, Done,
    ]
    assert events[0] == ToolCallStart(id="call_ag_conv-1_1", name="system__tool_a", index=0)
    assert events[1] == ToolCallDelta(
        id="call_ag_conv-1_1", arguments_delta='{"path": "x"}', index=0,
    )
    assert events[2] == ToolCallEnd(
        id="call_ag_conv-1_1", name="system__tool_a", arguments={"path": "x"}, index=0,
    )
    done = events[-1]
    assert done.stop_reason == "tool_use", "a Primer tool call ends the step"
    assert done.raw_reason == "tool_calls"
    assert tr.done


def test_direct_alias_call_expands_the_same_way():
    tr = AntigravityStreamTranslator(ALIASES)
    events = _feed(tr, {
        "event": "step_update",
        "step_update": {
            "conversation_id": "conv-1",
            "step_index": 3,
            "step_type": "tool",
            "state": "ACTIVE",
            "tool_name": "b__y",
            "tool_info": {"name": "b__y", "parameters": {"q": 2}},
        },
    })
    assert [type(e) for e in events] == [ToolCallStart, ToolCallDelta, ToolCallEnd]
    assert events[0].name == "system__tool_b"
    assert events[2].arguments == {"q": 2}


def test_parallel_calls_in_one_step_each_emit_with_distinct_ids():
    """Two calls to the SAME tool in one step (different arguments): both emit."""
    tr = AntigravityStreamTranslator(ALIASES)
    first = _feed(tr, _mcp_tool_step("a__x", {"path": "a"}, step_index=2))
    second = _feed(tr, _mcp_tool_step("a__x", {"path": "b"}, step_index=2))
    assert [type(e) for e in first] == [ToolCallStart, ToolCallDelta, ToolCallEnd]
    assert [type(e) for e in second] == [ToolCallStart, ToolCallDelta, ToolCallEnd]
    assert first[0].id == "call_ag_conv-1_2"
    assert second[0].id == "call_ag_conv-1_2_1", "the second parallel call gets its own id"
    assert first[2].arguments == {"path": "a"} and second[2].arguments == {"path": "b"}


def test_parallel_calls_without_a_step_index_each_emit():
    """A step_index of None (or a bool) never dedups: parallel calls all emit."""
    tr = AntigravityStreamTranslator(ALIASES)
    first = _feed(tr, _mcp_tool_step("a__x", {"path": "a"}, step_index=None))
    second = _feed(tr, _mcp_tool_step("a__x", {"path": "b"}, step_index=None))
    assert [type(e) for e in first] == [ToolCallStart, ToolCallDelta, ToolCallEnd]
    assert [type(e) for e in second] == [ToolCallStart, ToolCallDelta, ToolCallEnd]
    bool_tr = AntigravityStreamTranslator(ALIASES)
    first = _feed(bool_tr, _mcp_tool_step("a__x", {"path": "a"}, step_index=True))
    second = _feed(bool_tr, _mcp_tool_step("a__x", {"path": "b"}, step_index=True))
    assert len(first) == 3 and len(second) == 3, "a bool step_index is not an index"


def test_duplicate_active_broadcast_of_the_same_step_is_ignored():
    """The exact same trajectory step reported twice (same args) emits once."""
    tr = AntigravityStreamTranslator(ALIASES)
    first = _feed(tr, _mcp_tool_step("a__x", {"path": "x"}, step_index=2))
    assert len(first) == 3
    assert _feed(tr, _mcp_tool_step("a__x", {"path": "x"}, step_index=2)) == []


def test_resident_non_primer_tools_are_dropped():
    """manage_task, list_resources, read_resource and a wrong server: nothing emitted."""
    for step in (
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1, "step_type": "tool", "state": "ACTIVE",
                "tool_info": {"name": "manage_task", "parameters": {"task": "x"}},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 2, "step_type": "tool", "state": "ACTIVE",
                "tool_info": {"name": "list_resources", "parameters": {}},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 3, "step_type": "tool", "state": "ACTIVE",
                "tool_info": {"name": "read_resource", "parameters": {"id": "r"}},
            },
        },
        _mcp_tool_step("a__x", {"path": "x"}, step_index=4, server="q"),
        _mcp_tool_step("nope__z", {"path": "x"}, step_index=5),
    ):
        tr = AntigravityStreamTranslator(ALIASES)
        assert _feed(tr, step) == [], step["step_update"]["tool_info"]["name"]
        assert not tr.done


def test_non_active_tool_states_are_ignored():
    tr = AntigravityStreamTranslator(ALIASES)
    step = _mcp_tool_step("a__x", {"path": "x"})
    step["step_update"]["state"] = "DONE"
    assert _feed(tr, step) == []


def test_result_usage_zeroed_after_a_tool_round_keeps_the_step_usage():
    """A tool round's result may carry ZEROED usage; the step's real usage rides out."""
    tr = AntigravityStreamTranslator(ALIASES)
    tool_step = _mcp_tool_step("a__x", {"path": "x"})
    tool_step["step_update"]["usage"] = {"input_tokens": 30, "output_tokens": 12}
    events = _feed(
        tr,
        tool_step,
        _result(usage={"input_tokens": 0, "output_tokens": 0}),
    )
    assert isinstance(events[3], Usage)
    assert (events[3].input_tokens, events[3].output_tokens) == (30, 12)
    assert events[-1] == Done(stop_reason="tool_use", raw_reason="tool_calls")


# ---- json_schema steps ---------------------------------------------------------------


def test_schema_step_buffers_and_emits_the_structured_output_once():
    tr = AntigravityStreamTranslator(ALIASES, has_json_schema=True)
    events = _feed(
        tr,
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1, "step_type": "agent_response",
                "state": "ACTIVE", "text_delta": '{"answer": "hi"}',
            },
        },
    )
    assert events == [], "a json_schema step streams nothing until the result"
    events = _feed(tr, {
        "event": "result",
        "result": {
            "conversation_id": "conv-1",
            "status": "SUCCESS",
            "finished_reason": "STOP",
            "structured_output": {"answer": "hi"},
            "usage": {"input_tokens": 3, "output_tokens": 4},
        },
    })
    assert events[0] == TextDelta(text='{"answer": "hi"}', index=0)
    assert isinstance(events[1], Usage) and events[2].stop_reason == "stop"


def test_schema_step_falls_back_to_the_fence_stripped_buffered_text():
    tr = AntigravityStreamTranslator(ALIASES, has_json_schema=True)
    fenced = '```json\n{"answer": "hi"}\n```'
    events = _feed(
        tr,
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1, "step_type": "agent_response",
                "state": "ACTIVE", "text_delta": fenced,
            },
        },
        _result(usage={"input_tokens": 3, "output_tokens": 4}),
    )
    assert events[0] == TextDelta(text='{"answer": "hi"}', index=0), "the fence is stripped"
    assert isinstance(events[1], Usage) and events[2].stop_reason == "stop"


def test_schema_step_multi_turn_broadcast_keeps_only_the_last_answer():
    """A real agy --json-schema step whose internal validation loop runs
    several turns broadcasts each attempt's FULL text (the CLI's stream-json
    re-sends the whole step, it never streams incremental deltas). Only the
    last step's text is the answer: appending the attempts produced
    concatenated (invalid) JSON on a live agy run (2026-12-01 verification).
    """
    tr = AntigravityStreamTranslator(ALIASES, has_json_schema=True)
    for step in (2, 3, 4, 5):
        events = _feed(
            tr,
            {
                "event": "step_update",
                "step_update": {
                    "step_index": step, "step_type": "agent_response",
                    "state": "DONE",
                    "text_delta": '{"verdict": "pass", "score": 100}\n',
                },
            },
        )
        assert events == [], "a json_schema step streams nothing until the result"
    events = _feed(tr, _result(usage={"input_tokens": 3, "output_tokens": 4}))
    assert events[0] == TextDelta(text='{"verdict": "pass", "score": 100}', index=0)
    assert isinstance(events[1], Usage) and events[2].stop_reason == "stop"


@pytest.mark.parametrize(
    "text,expected",
    [
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ('```\n{"a": 1}\n```', '{"a": 1}'),
        ('  ```json\n{"a": 1}\n```  ', '{"a": 1}'),
        ('{"a": 1}', '{"a": 1}'),
        ("  plain text  ", "plain text"),
    ],
)
def test_strip_json_fence(text: str, expected: str):
    assert _strip_json_fence(text) == expected


# ---- failing turns --------------------------------------------------------------------


def test_failed_turn_before_any_event_is_a_classified_fatal_error():
    tr = AntigravityStreamTranslator(ALIASES)
    events = _feed(tr, _result(status="ERROR"))
    assert len(events) == 1
    err = events[0]
    assert isinstance(err, Error) and err.fatal
    assert err.code == "antigravity_turn_failed"
    assert tr.done
    assert isinstance(tr.classify_last_error(), ProviderError)


def test_failed_turn_auth_wording_classifies_as_authentication():
    tr = AntigravityStreamTranslator(ALIASES)
    events = _feed(tr, {
        "event": "result",
        "result": {
            "conversation_id": "conv-1", "status": "ERROR",
            "error": "authentication required: not logged in",
            "finished_reason": "STOP",
        },
    })
    assert isinstance(events[0], Error) and events[0].fatal
    assert events[0].code == "antigravity_not_authenticated"
    assert isinstance(tr.classify_last_error(), AuthenticationError)


def test_failed_turn_after_a_primer_tool_call_is_not_an_error():
    """A tool round the CLI then reports as non-SUCCESS still ends as tool_use."""
    tr = AntigravityStreamTranslator(ALIASES)
    events = _feed(tr, _mcp_tool_step("a__x", {"path": "x"}), _result(status="ERROR"))
    assert not any(isinstance(e, Error) for e in events)
    assert events[-1] == Done(stop_reason="tool_use", raw_reason="tool_calls")


# ---- classify_error --------------------------------------------------------------------


def test_classify_authentication():
    for message in ("authentication required", "Not logged in", "auth_revoked", "401 unauthorized"):
        exc = classify_error(message)
        assert isinstance(exc, AuthenticationError), message
        assert exc.code == "antigravity_not_authenticated"


def test_classify_rate_limit_and_quota():
    for message in ("429 too many requests", "rate limit exceeded", "quota exceeded", "resource_exhausted"):
        exc = classify_error(message)
        assert isinstance(exc, RateLimitError), message
        assert exc.code == "antigravity_rate_limited"


def test_classify_context_overflow():
    exc = classify_error("prompt is too long: 120000 tokens > 99000 maximum")
    assert isinstance(exc, BadRequestError)
    assert exc.code == "bad_request"
    assert is_context_overflow(exc)


def test_classify_transient_and_timeout():
    for message in ("503 service unavailable", "upstream overloaded", "request timed out", "print_timeout", "connection refused"):
        exc = classify_error(message)
        assert isinstance(exc, TransientError), message
        assert exc.code == "antigravity_transient_error"


def test_classify_bad_request_and_generic_fallback():
    exc = classify_error("unknown model: gemini-9")
    assert isinstance(exc, BadRequestError) and exc.code == "antigravity_bad_request"
    exc = classify_error("the turn failed for reasons unknown")
    assert isinstance(exc, ProviderError) and exc.code == "antigravity_turn_failed"


def test_classify_uses_the_recorded_error_message():
    tr = AntigravityStreamTranslator(ALIASES)
    _feed(tr, {
        "event": "result",
        "result": {
            "conversation_id": "conv-1", "status": "ERROR",
            "error": "please sign in again", "finished_reason": "STOP",
        },
    })
    exc = tr.classify_last_error()
    assert isinstance(exc, AuthenticationError)
    assert exc.message == "please sign in again"


def test_classify_without_a_recorded_error_is_generic():
    tr = AntigravityStreamTranslator(ALIASES)
    exc = tr.classify_last_error()
    assert isinstance(exc, ProviderError) and exc.code == "antigravity_turn_failed"
