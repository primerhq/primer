"""A turn whose summary call fails (``until_answered``): the call is made again until the model answers, nothing of a
broken one is kept, and only a Stop ends the wait. A compaction somebody asks for by hand fails at once.
"""

from __future__ import annotations

import asyncio

import pytest

from primer.agent import base, lost_connection
from primer.agent.compaction import CompactionStrategy
from primer.agent.interrupt import Interrupted
from primer.agent.lost_connection import until_answered
from primer.coordinator.wait_signal import retry_wait_hook
from primer.model.chat import (
    Done,
    Error,
    ExtendedEvent,
    TextDelta,
    ToolCallEnd,
    ToolCallStart,
    ToolResultPart,
    _ModelRetry,
)
from primer.model.except_ import AuthenticationError, BadRequestError, NetworkError, ServerError
from primer.model.yield_ import CANCEL_REASON_PREEMPTED
from tests._support.message_text import message_text as _text
from tests._support.off_golden import (
    FnLLM,
    Gate,
    append_messages,
    assistant_message,
    joined_log,
    make_agent,
    make_executor,
    make_model,
    open_session,
    text_events,
    user_message,
)

DOWN = NetworkError("connection refused")
LOST = Error(code="network_error", message="peer closed connection", fatal=True)
REFUSED = Error(code="auth_error", message="bad key", fatal=True)
UNCLEAR = Error(code=None, message="odd", fatal=True)
TOO_LONG = "This model's maximum context length is 128000 tokens. However, your messages resulted in 130211 tokens."
SUMMARY = text_events("SUMMARY")
SAVES = [
    ToolCallStart(id="c1", name="save", index=0),
    ToolCallEnd(id="c1", arguments={}, index=0),
    Done(stop_reason="tool_use", raw_reason="tool_use"),
]


class _LLM(FnLLM):
    """``fn`` decides what each call does; the class has the settings the registry's retry wrapper passes on."""

    retries_transport_failures = True
    max_retries, retry_delay_seconds, retry_backoff_seconds = 3, 0.0, 0.0


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(lost_connection, "_MIN_WAIT_S", 0.0)


def _replies(*outcomes):
    return lambda n, messages, kwargs: outcomes[n - 1]


async def _ask(llm, told: list, *, interrupt: asyncio.Event | None = None) -> list:
    return [event async for event in until_answered(
        lambda: llm.stream(model="m", messages=[]), llm=llm, interrupt=interrupt, report=told.append,
    )]


def _waits(events) -> list[_ModelRetry]:
    """The retries among ``events``, without the ones that say the wait is over."""
    retries = [e.extended for e in events if isinstance(e, ExtendedEvent) and isinstance(e.extended, _ModelRetry)]
    return [r for r in retries if not r.answered]


async def _until(condition) -> None:
    async with asyncio.timeout(30):
        while not condition():
            await asyncio.sleep(0.01)


# ------------------------------------------------------------------------------------------ one call


@pytest.mark.parametrize("failure", [
    [LOST], [REFUSED], [UNCLEAR], DOWN, AuthenticationError("bad key"), ServerError("down"),
], ids=["lost", "refused", "unclear", "raised-network", "raised-auth", "raised-server"])
async def test_a_failed_call_is_made_again_until_the_model_answers(failure):
    llm, told = _LLM(_replies(*[failure] * 7, SUMMARY)), []
    assert await _ask(llm, told) == SUMMARY
    assert len(llm.calls) == 8
    assert [r.attempt for r in _waits(told)] == list(range(1, 8))
    assert told[-1].extended.answered


async def test_what_a_broken_call_had_written_is_dropped():
    llm = _LLM(_replies([TextDelta(text="half a ", index=0), LOST], SUMMARY))
    assert await _ask(llm, []) == SUMMARY


async def test_a_call_that_always_breaks_midway_gets_the_quick_retries_and_then_the_long_wait(monkeypatch):
    """The text it sends each time is thrown away, so it is no progress that would earn new quick retries."""
    monkeypatch.setattr(lost_connection, "retry_delay", lambda delay: 0.001)
    llm, told = _LLM(_replies(*[[TextDelta(text="half a ", index=0), LOST]] * 5, SUMMARY)), []
    llm.retry_backoff_seconds = 0.05
    assert await _ask(llm, told) == SUMMARY
    waits = [r.wait_seconds for r in _waits(told)]
    assert waits[:3] == [0.001] * 3
    assert len(waits) == 5 and min(waits[3:]) >= 0.05


async def test_a_prompt_that_does_not_fit_is_left_to_the_caller():
    raised = _LLM(_replies(BadRequestError(TOO_LONG)))
    with pytest.raises(BadRequestError):
        await _ask(raised, [])
    sent = [Error(code="context_length_exceeded", message=TOO_LONG, fatal=True)]
    yielded = _LLM(_replies(sent))
    assert await _ask(yielded, []) == sent
    assert len(raised.calls) == len(yielded.calls) == 1


async def test_the_wait_is_over_when_the_model_says_that_the_prompt_does_not_fit():
    told: list = []
    with pytest.raises(BadRequestError):
        await _ask(_LLM(_replies(DOWN, BadRequestError(TOO_LONG))), told)
    assert len(_waits(told)) == 1 and told[-1].extended.answered


async def test_a_model_without_the_retry_wrapper_fails_at_once():
    llm = FnLLM(_replies(DOWN))
    with pytest.raises(NetworkError):
        await _ask(llm, [])
    assert len(llm.calls) == 1


async def test_a_stop_ends_the_wait():
    llm, told, stop = _LLM(lambda *_: DOWN), [], asyncio.Event()
    llm.retry_backoff_seconds = 60.0
    asking = asyncio.create_task(_ask(llm, told, interrupt=stop))
    await _until(lambda: told)
    stop.set()
    with pytest.raises(Interrupted):
        await asyncio.wait_for(asking, 5)
    assert len(llm.calls) == 1


async def test_a_stop_ends_the_call_itself():
    entered, stop = asyncio.Event(), asyncio.Event()
    llm = _LLM(lambda *_: Gate(entered, asyncio.Event(), SUMMARY))
    asking = asyncio.create_task(_ask(llm, [], interrupt=stop))
    await asyncio.wait_for(entered.wait(), 5)
    stop.set()
    with pytest.raises(Interrupted):
        await asyncio.wait_for(asking, 5)


async def test_the_worker_is_told_that_the_turn_only_waits():
    seen: list[bool] = []
    token = retry_wait_hook.set(seen.append)
    try:
        await _ask(_LLM(_replies(DOWN, SUMMARY)), [])
    finally:
        retry_wait_hook.reset(token)
    assert seen == [True, False]


async def test_a_compaction_asked_for_by_hand_fails_at_once():
    llm = _LLM(lambda *_: DOWN)
    history = [m for i in range(6) for m in (user_message(f"q{i}"), assistant_message(f"a{i}"))]
    with pytest.raises(NetworkError):
        await CompactionStrategy(tail_turns=1).force_compact(
            agent=make_agent(), llm=llm, model=make_model(), history=history,
        )
    assert len(llm.calls) == 1


# --------------------------------------------------------------------------- whole turns, real session


@pytest.fixture
async def opened(tmp_path):
    """Opens a session on a workspace of its own; closes them all afterwards."""
    closing = []

    async def _open(name: str = "one"):
        (tmp_path / name).mkdir()
        backend, workspace, session = await open_session(tmp_path / name)
        closing.extend([session, backend])
        return workspace, session

    yield _open
    for thing in closing:
        await thing.aclose()


async def _long_history(workspace, session) -> None:
    """Over the trigger, so the next turn summarises before its first call."""
    for i in range(6):
        await append_messages(workspace, session, user_message(chr(65 + i) * 120_000), assistant_message(f"r{i}"))
    await append_messages(workspace, session, user_message("QUESTION"))


def _is_summary(call: dict) -> bool:
    return call["kwargs"].get("max_output_tokens") == 4096


def _model(*, summaries, replies=()) -> _LLM:
    """``summaries(n)`` is what the nth summary call does, ``replies`` what the turn's own calls do, then "done"."""
    own, asked = list(replies), []

    def fn(n, messages, kwargs):
        if kwargs.get("max_output_tokens") == 4096:
            asked.append(n)
            return summaries(len(asked))
        return own.pop(0) if own else text_events("done")

    return _LLM(fn)


def _record_tools(monkeypatch, executor) -> list[str]:
    ran: list[str] = []

    async def execute(call, *, principal=None):
        ran.append(call.id)
        return ToolResultPart(id=call.id, output="saved")

    monkeypatch.setattr(executor._tool_manager, "execute", execute)
    return ran


async def _stopped_while_waiting(executor) -> None:
    """Run a turn, and stop it at the first wait for its summary."""
    stop, events = asyncio.Event(), []
    executor.bind_interrupt_event(stop)

    async def run() -> None:
        async for event in executor.invoke([]):
            events.append(event)

    turn = asyncio.create_task(run())
    await _until(lambda: _waits(events) or turn.done())
    assert _waits(events), "the turn ended before it waited"
    stop.set()
    await asyncio.wait_for(turn, 10)


async def test_fifty_failures_leave_the_history_of_one(opened):
    shapes = []
    for name, failures in (("one", 1), ("fifty", 50)):
        workspace, session = await opened(name)
        await _long_history(workspace, session)
        llm = _model(summaries=lambda n, failures=failures: DOWN if n <= failures else SUMMARY)
        events = [event async for event in make_executor(session, llm).invoke([])]
        assert len(_waits(events)) == failures
        history = await make_executor(session, llm)._read_messages_jsonl()
        assert _text(history[-1]) == "done"
        assert len([m for m in history if "SUMMARY" in _text(m)]) == 1
        shapes.append([(m.role, len(m.parts), len(_text(m))) for m in history])
    assert shapes[0] == shapes[1]


async def test_a_stop_during_the_wait_leaves_the_history_as_it_was(opened):
    workspace, session = await opened()
    await _long_history(workspace, session)
    before = joined_log(workspace, session).read_text()
    llm = _model(summaries=lambda n: DOWN)
    llm.retry_backoff_seconds = 60.0
    executor = make_executor(session, llm)
    await _stopped_while_waiting(executor)
    assert executor.was_interrupted
    assert all(_is_summary(call) for call in llm.calls)
    assert joined_log(workspace, session).read_text() == before


@pytest.mark.parametrize(("reasons", "kept"), [
    (["the user cancels", "the worker stops"], "the user cancels"),
    (["the user cancels", "the worker stops", CANCEL_REASON_PREEMPTED], CANCEL_REASON_PREEMPTED),
    ([CANCEL_REASON_PREEMPTED, "the worker stops"], CANCEL_REASON_PREEMPTED),
], ids=["first", "lease-lost-last", "lease-lost-first"])
async def test_a_cancel_that_the_summary_swallows_is_sent_again_and_keeps_its_reason(opened, monkeypatch, reasons, kept):
    monkeypatch.setattr(base, "_CANCEL_AGAIN_S", 0.2)
    _, session = await opened()
    executor = make_executor(session, _model(summaries=lambda n: SUMMARY))
    started, swallowed, let_go, ended = (asyncio.Event() for _ in range(4))

    async def compact(**_) -> None:
        started.set()
        while not let_go.is_set():
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:  # as the handshake of a tool server does
                swallowed.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.set()

    async def run() -> None:
        async for _ in executor._compacting(compact, []):
            pass

    turn = asyncio.create_task(run())
    await asyncio.wait_for(started.wait(), 5)
    for reason in reasons:
        turn.cancel(reason)
        await asyncio.wait_for(swallowed.wait(), 5)
        await asyncio.sleep(0.01)
    let_go.set()
    # Cancelled more often than that, as a turn whose lease is lost is: the summary is still cancelled again.
    for _ in range(200):
        if turn.done():
            break
        turn.cancel(reasons[-1])
        await asyncio.wait({turn}, timeout=0.05)
    assert turn.done() and ended.is_set()
    with pytest.raises(asyncio.CancelledError) as caught:
        await turn
    assert caught.value.args == (kept,)


async def test_closing_the_turn_ends_the_summary_of_an_overflow(opened, monkeypatch):
    workspace, session = await opened()
    await append_messages(
        workspace, session, user_message("EARLIER"), assistant_message("answered"), user_message("QUESTION"),
    )
    llm = _model(summaries=lambda n: DOWN, replies=[SAVES, BadRequestError(TOO_LONG)])
    llm.retry_backoff_seconds = 60.0
    executor = make_executor(session, llm)
    _record_tools(monkeypatch, executor)
    seen: list[bool] = []
    seen_at_the_write: list[bool] = []
    persist = executor._persist_failed_turn

    async def _persist_failed_turn(*args) -> None:
        seen_at_the_write.extend(seen)
        await persist(*args)

    monkeypatch.setattr(executor, "_persist_failed_turn", _persist_failed_turn)
    token = retry_wait_hook.set(seen.append)
    try:
        events = executor.invoke([])
        async for event in events:
            if _waits([event]):
                break
        await events.aclose()
    finally:
        retry_wait_hook.reset(token)
    assert seen_at_the_write == [True, False], "the summary still waited when the turn wrote what it had done"


async def test_a_tool_the_summary_had_run_is_not_run_again(opened, monkeypatch):
    workspace, session = await opened()
    await _long_history(workspace, session)
    llm = _model(summaries=lambda n: {1: SAVES, 2: DOWN, 3: DOWN}.get(n, SUMMARY))
    executor = make_executor(session, llm)
    executor._agent = executor._agent.model_copy(update={"compaction_tool_access": True})
    ran = _record_tools(monkeypatch, executor)
    events = [event async for event in executor.invoke([])]
    assert ran == ["c1"]
    assert len(_waits(events)) == 2
    assert _text((await executor._read_messages_jsonl())[-1]) == "done"


async def test_a_stop_while_an_overflow_waits_for_its_summary_keeps_the_tool_round_that_ran(opened, monkeypatch):
    workspace, session = await opened()
    await append_messages(
        workspace, session, user_message("EARLIER"), assistant_message("answered"), user_message("QUESTION"),
    )
    llm = _model(summaries=lambda n: DOWN, replies=[SAVES, BadRequestError(TOO_LONG)])
    llm.retry_backoff_seconds = 60.0
    executor = make_executor(session, llm)
    ran = _record_tools(monkeypatch, executor)
    await _stopped_while_waiting(executor)
    assert executor.was_interrupted
    assert ran == ["c1"]
    kept = await make_executor(session, llm)._read_messages_jsonl()
    assert [m.role for m in kept[-2:]] == ["assistant", "tool"]
