"""A model call whose connection breaks (``primer.agent.lost_connection``): the loop asks again until it works, going on
from what had arrived, and adds nothing to the model's history. Only a Stop ends it.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import httpx
import httpx2

import pytest

from primer.agent import lost_connection
from primer.agent.cut_reply import so_far
from primer.agent.lost_connection import LOST_CALL_REFUSAL, LOST_REPLY_NOTICE, lost_error, next_call
from primer.agent.loop import run_agent_turn
from primer.coordinator.wait_signal import retry_wait_hook
from primer.llm.failure_kind import failure_kind
from primer.model.agent import Agent, AgentModel
from primer.model.chat import (
    Done,
    Error,
    ExtendedEvent,
    Message,
    ReasoningDelta,
    TextDelta,
    TextPart,
    ToolCallDelta,
    ToolCallEnd,
    ToolCallPart,
    ToolCallStart,
    TurnStreamFailure,
    _ExecutorToolResult,
    _LlmCall,
    _ModelRetry,
)
from primer.model.except_ import (
    BadRequestError,
    NetworkError,
    ProviderError,
    ProviderTimeoutError,
    RateLimitError,
    ServerError,
)
from primer.session.persistence import infer_agent_phase
from tests._resume_hook_fakes import drain
from tests._support.resolved_models import small_window_model as _model
from tests.agent.test_loop_cut_reply import _Manager, _ScriptedLLM, _end

LOST = Error(code="network_error", message="peer closed connection", fatal=True)


REFUSED = Error(code="auth_error", message="bad key", fatal=True)


class _LLM(_ScriptedLLM):
    retries_transport_failures = True
    max_retries, retry_delay_seconds, retry_backoff_seconds = 3, 0.0, 0.0


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(lost_connection, "_MIN_WAIT_S", 0.0)


async def _run(llm, **kwargs):
    out: list[Message] = []
    manager = _Manager()
    agent = Agent(id="a", description="d", model=AgentModel(profile_id="p"), **kwargs.pop("agent", {}))
    events = await drain(run_agent_turn(
        agent=agent, llm=llm, llm_model=_model(), tool_manager=manager,
        prompt=[Message(role="user", parts=[TextPart(text="go")])], messages_out=out, **kwargs,
    ))
    return events, out, manager


def _text(events) -> str:
    return "".join(e.text for e in events if isinstance(e, TextDelta))


def _retries(events) -> list[_ModelRetry]:
    return [e.extended for e in events if isinstance(e, ExtendedEvent) and isinstance(e.extended, _ModelRetry)]


async def test_a_reply_cut_by_a_lost_connection_goes_on_as_one_message():
    llm = _LLM([TextDelta(index=0, text="Hello "), LOST], _end("world"))
    events, out, _ = await _run(llm)
    assert _text(events) == "Hello world"
    assert [m.parts[0].text for m in out] == ["Hello world"]
    assert len([e for e in events if isinstance(e, Done)]) == 1
    assert not [e for e in events if isinstance(e, Error)]
    assert llm.sent[1]["messages"][-2] == so_far("Hello ")
    assert llm.sent[1]["messages"][-1].parts[0].text == LOST_REPLY_NOTICE


@pytest.mark.parametrize("first", [
    [LOST], [ReasoningDelta(index=0, text="hm"), LOST], NetworkError("connection refused"),
])
async def test_a_call_that_gave_nothing_is_made_again_and_leaves_no_trace(first):
    llm = _LLM(first, _end("ok"))
    events, out, _ = await _run(llm)
    assert _text(events) == "ok" and len(out) == 1
    assert not [e for e in events if isinstance(e, (Error, ReasoningDelta))]
    assert llm.sent[1]["messages"] == llm.sent[0]["messages"]


async def test_there_is_no_fixed_number_of_attempts():
    llm = _LLM(*[[LOST]] * 10, *[[REFUSED]] * 10, *[[Error(code=None, message="odd", fatal=True)]] * 5, _end("ok"))
    events, _, _ = await _run(llm)
    assert _text(events) == "ok" and not [e for e in events if isinstance(e, Error)]
    assert [r.attempt for r in _retries(events) if not r.answered] == list(range(1, 26))


async def test_a_call_that_breaks_again_keeps_what_was_written():
    llm = _LLM([TextDelta(index=0, text="one "), LOST], [LOST], [TextDelta(index=0, text="two "), LOST], _end("three"))
    events, out, _ = await _run(llm)
    assert _text(events) == "one two three"
    assert [m.parts[0].text for m in out] == ["one two three"]
    assert llm.sent[2]["messages"][-2] == so_far("one ")
    assert llm.sent[3]["messages"][-2] == so_far("one two ")


_WHOLE_CALL = [
    ToolCallStart(id="tc", name="loop_tool", index=1), ToolCallDelta(id="tc", arguments_delta='{"a": 1}', index=1),
    ToolCallEnd(id="tc", arguments={"a": 1}, index=1),
]


def _calls(events) -> tuple[list[str], list[tuple]]:
    """The tool calls the transcript records, and their answers."""
    answers = [e.extended for e in events if isinstance(e, ExtendedEvent) and isinstance(e.extended, _ExecutorToolResult)]
    return [e.id for e in events if isinstance(e, ToolCallEnd)], [(a.call_id, a.output, a.error) for a in answers]


@pytest.mark.parametrize(("call", "recorded"), [(_WHOLE_CALL[:1], False), (_WHOLE_CALL, True)], ids=["half", "whole"])
async def test_a_tool_call_of_a_broken_reply_never_runs(call, recorded):
    llm = _LLM([TextDelta(index=0, text="look."), *call, LOST], _end(" ok"))
    events, out, manager = await _run(llm)
    assert manager.ran == []
    # A call that was finished is on the transcript, answered; one that was not leaves nothing. The model reads neither.
    assert _calls(events) == ((["tc"], [("tc", LOST_CALL_REFUSAL, True)]) if recorded else ([], []))
    assert [[p.text for p in m.parts] for m in out] == [["look. ok"]]


async def test_fifty_broken_tool_calls_leave_the_transcript_of_one():
    events, _, manager = await _run(_LLM(*[[*_WHOLE_CALL, LOST]] * 50, _end("ok")))
    assert manager.ran == [] and _calls(events) == (["tc"], [("tc", LOST_CALL_REFUSAL, True)])


async def test_a_tool_call_of_a_retry_that_works_runs_and_is_recorded_once():
    llm = _LLM([LOST], [*_WHOLE_CALL, Done(stop_reason="tool_use", raw_reason="tool_calls")], _end("ok"))
    events, _, manager = await _run(llm)
    ended, answers = _calls(events)
    assert len(manager.ran) == 1 and ended == ["tc"] and [a[0] for a in answers] == ["tc"]


async def test_a_reply_that_begins_again_is_not_kept_twice():
    long = "".join(f"line {i} of the answer. " for i in range(60))
    llm = _LLM([TextDelta(index=0, text=long), LOST], *[[ReasoningDelta(index=0, text="hm"), TextDelta(index=0, text=long), LOST]] * 5, _end("The end."))
    events, out, _ = await _run(llm)
    assert [m.parts[0].text for m in out] == [long + "The end."]
    assert _text(events) == long + "The end."       # nor on the transcript
    assert not [e for e in events if isinstance(e, ReasoningDelta)]


async def test_a_retry_that_goes_on_with_a_word_the_reply_has_is_kept():
    llm = _LLM([TextDelta(index=0, text="no, "), LOST], [TextDelta(index=0, text="no"), Done(stop_reason="stop", raw_reason="stop")])
    events, out, _ = await _run(llm)
    assert _text(events) == "no, no" and [m.parts[0].text for m in out] == ["no, no"]


@pytest.mark.parametrize("text", ["Hello", "[#12] Hello"], ids=["plain", "with-an-anchor"])
def test_a_model_that_only_begins_again_gets_the_backoff(text):
    call = None
    for _ in range(5):
        call = next_call(
            LOST, llm=_tuned(), before=call, received=[TextDelta(index=0, text=text)], interrupt=None, endless=True,
            so_far="Hello world",
        )
    assert call.dry == 5 and call.wait >= 300


_CUT_CALL = [ToolCallStart(id="tc", name="loop_tool", index=0), LOST]


@pytest.mark.parametrize("failure", [[LOST], [REFUSED], _CUT_CALL], ids=["nothing", "refused", "cut-call"])
async def test_fifty_failures_leave_the_history_of_one(failure):
    async def after(failures: int):
        llm = _LLM(*[failure] * failures, _end("ok"))
        _, out, _ = await _run(llm)
        return llm, out

    (_, one), (llm, fifty) = await after(1), await after(50)
    assert fifty == one and [m.parts[0].text for m in fifty] == ["ok"]
    assert len(llm.sent) == 51
    assert all(call["messages"] == llm.sent[0]["messages"] for call in llm.sent)


async def test_fifty_failures_after_some_text_send_the_same_prompt_each_time():
    llm = _LLM([TextDelta(index=0, text="one "), LOST], *[_CUT_CALL] * 25, *[[LOST]] * 24, _end("two"))
    _, out, _ = await _run(llm)
    assert [[p.text for p in m.parts] for m in out] == [["one two"]]
    assert all(call["messages"] == llm.sent[1]["messages"] for call in llm.sent[2:])
    assert not [p for call in llm.sent for m in call["messages"] for p in m.parts if isinstance(p, ToolCallPart)]


async def test_a_long_outage_leaves_one_call_record_until_the_model_answers():
    events, _, _ = await _run(_LLM(*[[LOST]] * 20, _end("ok")))
    calls = [e.extended.status for e in events if isinstance(e, ExtendedEvent) and isinstance(e.extended, _LlmCall)]
    assert calls == ["error", "ok"]


async def test_a_stop_ends_the_wait(monkeypatch):
    monkeypatch.setattr(_LLM, "retry_backoff_seconds", 3600.0)
    stop, stopped = asyncio.Event(), []
    asyncio.get_running_loop().call_later(0.05, stop.set)
    llm = _LLM([LOST], _end("never"))
    events, _, _ = await asyncio.wait_for(_run(llm, interrupt=stop, interrupted_out=stopped), 5)
    assert stopped == [True] and _text(events) == ""


async def test_the_wait_does_not_use_up_the_turns_time_limit(monkeypatch):
    monkeypatch.setattr(_LLM, "retry_backoff_seconds", 1.2)
    started = time.monotonic()
    llm = _LLM([LOST], [ToolCallStart(id="tc", name="loop_tool", index=0),
                        ToolCallEnd(id="tc", arguments={}, index=0), Done(stop_reason="tool_use", raw_reason="t")], _end("ok"))
    events, _, _ = await _run(llm, agent={"max_turn_seconds": 1})
    assert time.monotonic() - started > 1 and _text(events) == "ok"


async def test_the_worker_is_told_that_the_turn_only_waits():
    seen: list[bool] = []
    token = retry_wait_hook.set(seen.append)
    try:
        await _run(_LLM([LOST], [LOST], _end("ok")))
    finally:
        retry_wait_hook.reset(token)
    assert seen == [True, False, True, False]


async def test_a_model_without_the_retry_wrapper_fails_at_once():
    llm = _ScriptedLLM([TextDelta(index=0, text="Hello "), LOST], _end("never"))
    with pytest.raises(TurnStreamFailure):
        await _run(llm)
    assert len(llm.sent) == 1


def _tuned(**limits):
    return SimpleNamespace(**{
        "retries_transport_failures": True, "max_retries": 3, "retry_delay_seconds": 5.0, "retry_backoff_seconds": 300.0, **limits,
    })


def _quota() -> Exception:
    error = Exception("quota")
    error.code = "insufficient_quota"
    return error


@pytest.mark.parametrize("failure", [
    Error(code="context_length_exceeded", message="prompt is too long", fatal=True),
    BadRequestError("prompt is too long: 210000 tokens > 200000 maximum"),
])
def test_a_prompt_that_does_not_fit_is_not_sent_again(failure):
    assert lost_error(failure) is None


@pytest.mark.parametrize(("failure", "code"), [
    (REFUSED, "auth_error"),
    (Error(code="bad_request", message="no", fatal=True), "bad_request"),
    (Error(code="insufficient_quota", message="quota", fatal=True), "insufficient_quota"),
    (RateLimitError("all members failed", code="pool_refused"), "pool_refused"),
    (RateLimitError("quota", code="rate_limit", cause=_quota()), "rate_limit"),
    (ProviderTimeoutError("too long", code="generation_timeout"), "generation_timeout"),
    (BadRequestError("no"), "request_refused"),
    (ProviderError("too large", status_code=413), "request_refused"),
    (RuntimeError("a bug"), "request_refused"),
])
def test_a_refusal_waits_out_the_backoff_and_keeps_its_name(failure, code):
    assert failure_kind(failure) == "refused"
    call = next_call(failure, llm=_tuned(), before=None, received=[TextDelta(index=0, text="hi")], interrupt=None, endless=True)
    assert call is not None and call.error.code == code and 300 <= call.wait <= 330


@pytest.mark.parametrize(("failure", "code"), [
    (ServerError("bad gateway", code="E502", status_code=502), "network_error"),
    (RateLimitError("slow down", code="too_many"), "rate_limit"),
    (ProviderTimeoutError("silent", code="stream_timeout"), "stream_timeout"),
])
def test_a_raised_failure_stays_a_lost_connection_whatever_its_code(failure, code):
    error = lost_error(failure)
    assert error is not None and error.code == code and lost_error(error) is error


@pytest.mark.parametrize("failure", [
    ProviderError("odd"),
    ProviderError("the CLI died", code="claude_code_cli_failed"),
    Error(code="claude_code_result_error", message="failed", fatal=True),
    Error(code="codex_turn_failed", message="failed", fatal=True),
])
def test_a_failure_that_does_not_say_what_it_was(failure):
    assert failure_kind(failure) == "unclear"
    error = lost_error(failure)
    assert error is not None and failure_kind(error) == "unclear"


@pytest.mark.parametrize("cut", [[ToolCallStart(id="tc", name="t", index=0)], [ReasoningDelta(index=0, text="hm"), LOST]])
def test_a_call_that_broke_midway_gets_the_quick_retries_and_then_the_backoff(cut):
    call, waits = None, []
    for _ in range(5):
        call = next_call(LOST, llm=_tuned(), before=call, received=cut, interrupt=None, endless=True)
        waits.append(call.wait)
    assert all(5 <= w <= 10 for w in waits[:3]) and all(300 <= w <= 330 for w in waits[3:])
    # Text that arrives starts the count over.
    again = next_call(LOST, llm=_tuned(), before=call, received=[TextDelta(index=0, text="hi")], interrupt=None, endless=True)
    assert again.dry == 1 and 5 <= again.wait <= 10


@pytest.mark.parametrize("received", [[], [LOST]])
def test_a_call_that_gave_nothing_goes_to_the_backoff(received):
    call = next_call(LOST, llm=_tuned(), before=None, received=received, interrupt=None, endless=True)
    assert 300 <= call.wait <= 330


@pytest.mark.parametrize(("asked", "low", "high"), [("40", 40, 40), ("9000", 300, 300), ("0", 300, 330)])
def test_the_time_a_provider_names_is_kept_up_to_the_backoff(asked, low, high):
    cause = Exception("429")
    cause.response = SimpleNamespace(headers={"retry-after": asked})
    failure = RateLimitError("slow down", cause=cause)
    call = next_call(failure, llm=_tuned(), before=None, received=[], interrupt=None, endless=True)
    assert low <= call.wait <= high


def test_a_backoff_of_nothing_is_not_a_busy_loop(monkeypatch):
    monkeypatch.undo()
    call = next_call(LOST, llm=_tuned(retry_backoff_seconds=0.0), before=None, received=[], interrupt=None, endless=True)
    assert call.wait == 1.0


def test_the_session_says_that_it_is_retrying():
    assert infer_agent_phase(ExtendedEvent(extended=_ModelRetry(attempt=1, wait_seconds=1.0))) == "retrying"


@pytest.mark.parametrize("retries", [3, 0])
def test_the_wrapper_passes_the_providers_settings_on(retries):
    from primer.llm.retrying import RetryingLLM

    limits = SimpleNamespace(max_retries=retries, retry_delay_seconds=2.0, retry_backoff_seconds=60.0)
    llm = RetryingLLM(SimpleNamespace(), SimpleNamespace(limits=limits))
    assert llm.retries_transport_failures is True
    assert (llm.max_retries, llm.retry_delay_seconds, llm.retry_backoff_seconds) == (retries, 2.0, 60.0)


@pytest.mark.parametrize(("broken", "sent"), [
    ([LOST], 1), ([TextDelta(index=0, text="hi "), LOST], 4), ([REFUSED], 1),
], ids=["nothing", "midway", "refused"])
async def test_a_run_that_nobody_can_stop_gets_the_quick_retries_only(broken, sent):
    llm = _LLM(*[broken] * 9)
    with pytest.raises(TurnStreamFailure):
        await _run(llm, waits_for_model=False)
    assert len(llm.sent) == sent


async def test_a_blank_start_is_not_continued():
    llm = _LLM([TextDelta(index=0, text="\n\n"), LOST], _end("ok"))
    _, out, _ = await _run(llm)
    assert llm.sent[1]["messages"] == llm.sent[0]["messages"]
    assert [m.parts[0].text for m in out] == ["ok"]


async def test_the_retrying_state_ends_when_the_model_answers():
    llm = _LLM([LOST], [ReasoningDelta(index=0, text="hm"), *_end("ok")])
    events, _, _ = await _run(llm)
    assert [r.answered for r in _retries(events)] == [False, True]
    phases = [p for e in events if (p := infer_agent_phase(e)) is not None]
    assert phases[:2] == ["retrying", "thinking"]


@pytest.mark.parametrize("failure", [
    httpx.RemoteProtocolError("peer closed connection"),
    httpx.ReadTimeout("slow"),
    httpx2.RemoteProtocolError("peer closed connection"),
    httpx2.ReadError("reset"),
])
def test_a_dropped_stream_is_a_network_error_for_every_provider(failure):
    from primer.common.anthropic_errors import classify_anthropic_exception
    from primer.common.google_errors import classify_google_exception
    from primer.common.openai_errors import classify_openai_exception

    for classify in (classify_openai_exception, classify_anthropic_exception, classify_google_exception):
        assert classify(failure).code == "network_error"
