"""A model call whose connection breaks (``primer.agent.lost_connection``): the loop asks again until it works, going on
from what had arrived. Only a Stop, the turn's own time limit or a provider with retries off ends the turn.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import httpx2

import pytest

from primer.agent import lost_connection
from primer.agent.cut_reply import so_far
from primer.agent.lost_connection import LOST_CALL_REFUSAL, LOST_REPLY_NOTICE, lost_error, retry_wait
from primer.agent.loop import run_agent_turn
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
    ToolCallStart,
    ToolResultPart,
    TurnStreamFailure,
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


class _LLM(_ScriptedLLM):
    retries_transport_failures = True


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(lost_connection, "retry_wait", lambda attempt: 0.0)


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
    llm = _LLM(*[[LOST]] * 25, _end("ok"))
    events, _, _ = await _run(llm)
    assert _text(events) == "ok"
    assert [r.attempt for r in _retries(events) if not r.answered] == list(range(1, 26))


async def test_a_call_that_breaks_again_keeps_what_was_written():
    llm = _LLM([TextDelta(index=0, text="one "), LOST], [LOST], [TextDelta(index=0, text="two "), LOST], _end("three"))
    events, out, _ = await _run(llm)
    assert _text(events) == "one two three"
    assert [m.parts[0].text for m in out] == ["one two three"]
    assert llm.sent[2]["messages"][-2] == so_far("one ")
    assert llm.sent[3]["messages"][-2] == so_far("one two ")


@pytest.mark.parametrize("tail", [
    [], [ToolCallDelta(id="tc", arguments_delta='{"a": 1}', index=1), ToolCallEnd(id="tc", arguments={"a": 1}, index=1)],
])
async def test_a_tool_call_of_a_broken_reply_never_runs_and_says_so(tail):
    llm = _LLM([TextDelta(index=0, text="look."), ToolCallStart(id="tc", name="loop_tool", index=1), *tail, LOST], _end("ok"))
    events, out, manager = await _run(llm)
    assert manager.ran == []
    results = [p for m in out for p in m.parts if isinstance(p, ToolResultPart)]
    assert [(r.id, r.output, r.error) for r in results] == [("tc", LOST_CALL_REFUSAL, True)]
    assert out[-1].parts[0].text == "ok"


async def test_a_stop_ends_the_wait(monkeypatch):
    monkeypatch.setattr(lost_connection, "retry_wait", lambda attempt: 3600.0)
    stop, stopped = asyncio.Event(), []
    asyncio.get_running_loop().call_later(0.05, stop.set)
    llm = _LLM([LOST], _end("never"))
    events, _, _ = await asyncio.wait_for(_run(llm, interrupt=stop, interrupted_out=stopped), 5)
    assert stopped == [True] and _text(events) == ""


async def test_the_turns_own_time_limit_ends_it(monkeypatch):
    monkeypatch.setattr(lost_connection, "retry_wait", lambda attempt: 3600.0)
    llm = _LLM([LOST], _end("never"))
    with pytest.raises(TurnStreamFailure) as failure:
        await _run(llm, agent={"max_turn_seconds": 60})
    assert failure.value.error.code == "network_error" and len(llm.sent) == 1


async def test_a_provider_with_retries_off_fails_at_once():
    llm = _ScriptedLLM([TextDelta(index=0, text="Hello "), LOST], _end("never"))
    with pytest.raises(TurnStreamFailure):
        await _run(llm)
    assert len(llm.sent) == 1


def _quota() -> Exception:
    error = Exception("quota")
    error.code = "insufficient_quota"
    return error


@pytest.mark.parametrize("failure", [
    Error(code="auth_error", message="bad key", fatal=True),
    Error(code="bad_request", message="no", fatal=True),
    Error(code="generation_timeout", message="too long", fatal=True),
    RateLimitError("all members failed", code="pool_refused"),
    RateLimitError("quota", code="rate_limit", cause=_quota()),
    Error(code="context_length_exceeded", message="prompt is too long", fatal=True),
    BadRequestError("no"),
    ProviderTimeoutError("too long", code="generation_timeout"),
    ProviderError("too large", status_code=413),
    Error(code="insufficient_quota", message="quota", fatal=True),
    RuntimeError("a bug"),
])
def test_what_is_not_a_lost_connection(failure):
    assert lost_error(failure) is None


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


def test_the_wait_grows_to_a_minute():
    assert 0.5 <= retry_wait(1) <= 1.0
    assert all(30.0 <= retry_wait(n) <= 60.0 for n in (7, 50, 5000))


def test_the_session_says_that_it_is_retrying():
    assert infer_agent_phase(ExtendedEvent(extended=_ModelRetry(attempt=1, wait_seconds=1.0))) == "retrying"


def test_the_wrapper_says_whether_retries_are_on():
    from primer.llm.retrying import RetryingLLM

    def wrapped(retries: int) -> bool:
        limits = SimpleNamespace(max_retries=retries)
        return RetryingLLM(SimpleNamespace(), SimpleNamespace(limits=limits)).retries_transport_failures

    assert wrapped(3) is True and wrapped(0) is False


async def test_an_error_nobody_classified_gets_a_few_calls():
    unclear = Error(code=None, message="upstream melted down", fatal=True)
    llm = _LLM(*[[TextDelta(index=0, text="same"), unclear]] * 9)
    with pytest.raises(TurnStreamFailure):
        await _run(llm)
    assert len(llm.sent) == 6


async def test_an_unclear_error_after_a_long_outage_does_not_end_the_turn():
    unclear = Error(code=None, message="upstream melted down", fatal=True)
    llm = _LLM(*[[LOST]] * 9, [unclear], [LOST], _end("ok"))
    events, _, _ = await _run(llm)
    assert _text(events) == "ok"


async def test_a_run_that_nobody_can_stop_gets_a_few_calls():
    llm = _LLM(*[[LOST]] * 9)
    with pytest.raises(TurnStreamFailure):
        await _run(llm, waits_for_model=False)
    assert len(llm.sent) == 6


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
