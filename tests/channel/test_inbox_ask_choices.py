"""A choices question's channel reply: the person's text is read into the answer object here.

Every channel (and the thread-mapped reply path) answers through ``ChannelInbox.handle_response``: a reply to an
``ask_user`` park that carries ``choices`` is parsed into ``{choices: [...], other}`` before it is published, so the
same rules the respond route enforces hold on the channel too. A reply that is no answer refuses with a notice and
keeps the question open (nothing is published, nothing is cleared).
"""

from __future__ import annotations

import datetime
import pytest

from primer.bus.in_memory import InMemoryEventBus
from primer.channel.inbox import ChannelInbox
from primer.model.envelope import ResponseEnvelope
from primer.model.workspace_session import AgentSessionBinding, SessionStatus, WorkspaceSession
from tests.conftest import _FakeStorageProvider


CHOICES = [
    {"label": "Blue", "description": "the safe one"},
    {"label": "Green", "description": None},
    {"label": "Red", "description": None},
]


def _parked_session(sid: str, *, multiple: bool = False, allow_other: bool = True) -> WorkspaceSession:
    now = datetime.datetime.now(datetime.timezone.utc)
    return WorkspaceSession(
        id=sid,
        workspace_id="ws-1",
        binding=AgentSessionBinding(kind="agent", agent_id="agt"),
        status=SessionStatus.RUNNING,
        created_at=now,
        parked_status="parked",
        parked_at=now,
        parked_state={
            "tool_call_id": "tc-1",
            "yielded": {
                "tool_name": "ask_user",
                "event_key": f"ask_user:{sid}:tc-1",
                "resume_metadata": {
                    "prompt": "pick", "response_schema": None,
                    "choices": CHOICES, "multiple": multiple, "allow_other": allow_other,
                },
            },
        },
    )


def _inbox_env(text: str) -> ResponseEnvelope:
    return ResponseEnvelope(
        kind="ask_user", workspace_id="ws-1", session_id="s-1",
        tool_call_id="tc-1", response=text, decision=None, reason=None,
    )


@pytest.mark.asyncio
async def test_a_number_reply_is_published_as_the_choice_answer() -> None:
    from primer.model.ask_choices import ChoicesAnswerRefusedError  # noqa: F401 (absence check below)

    sp = _FakeStorageProvider()
    await sp.get_storage(WorkspaceSession).create(_parked_session("s-1"))
    bus = InMemoryEventBus()
    await bus.initialize()
    try:
        inbox = ChannelInbox(event_bus=bus, storage_provider=sp)
        events = bus.subscribe()
        await inbox.handle_response(_inbox_env("2"))
        event = await _next_ask_event(events)
        assert event.event_key == "ask_user:s-1:tc-1"
        assert event.payload["response"] == {"choices": ["Green"], "other": None}
    finally:
        await bus.aclose()


@pytest.mark.asyncio
async def test_numbered_replies_pick_in_order_when_multiple() -> None:
    sp = _FakeStorageProvider()
    await sp.get_storage(WorkspaceSession).create(_parked_session("s-1", multiple=True))
    bus = InMemoryEventBus()
    await bus.initialize()
    try:
        inbox = ChannelInbox(event_bus=bus, storage_provider=sp)
        events = bus.subscribe()
        await inbox.handle_response(_inbox_env("3, 1"))
        event = await _next_ask_event(events)
        assert event.payload["response"] == {"choices": ["Red", "Blue"], "other": None}
    finally:
        await bus.aclose()


@pytest.mark.asyncio
async def test_free_text_is_the_other_answer_when_allowed() -> None:
    sp = _FakeStorageProvider()
    await sp.get_storage(WorkspaceSession).create(_parked_session("s-1"))
    bus = InMemoryEventBus()
    await bus.initialize()
    try:
        inbox = ChannelInbox(event_bus=bus, storage_provider=sp)
        events = bus.subscribe()
        await inbox.handle_response(_inbox_env("teal, please"))
        event = await _next_ask_event(events)
        assert event.payload["response"] == {"choices": [], "other": "teal, please"}
    finally:
        await bus.aclose()


@pytest.mark.asyncio
async def test_a_non_number_is_refused_when_the_question_has_no_other() -> None:
    from primer.model.ask_choices import ChoicesAnswerRefusedError

    sp = _FakeStorageProvider()
    await sp.get_storage(WorkspaceSession).create(
        _parked_session("s-1", allow_other=False)
    )
    bus = InMemoryEventBus()
    await bus.initialize()
    try:
        inbox = ChannelInbox(event_bus=bus, storage_provider=sp)
        events = bus.subscribe()
        with pytest.raises(ChoicesAnswerRefusedError) as exc_info:
            await inbox.handle_response(_inbox_env("teal, please"))
        assert "number" in exc_info.value.notice
        # nothing published: the question stays open
        assert await _nothing_on(events)
    finally:
        await bus.aclose()


@pytest.mark.asyncio
async def test_an_out_of_range_number_is_refused_and_keeps_the_question_open() -> None:
    from primer.model.ask_choices import ChoicesAnswerRefusedError

    sp = _FakeStorageProvider()
    await sp.get_storage(WorkspaceSession).create(_parked_session("s-1"))
    bus = InMemoryEventBus()
    await bus.initialize()
    try:
        inbox = ChannelInbox(event_bus=bus, storage_provider=sp)
        events = bus.subscribe()
        with pytest.raises(ChoicesAnswerRefusedError):
            await inbox.handle_response(_inbox_env("9"))
        assert await _nothing_on(events)
    finally:
        await bus.aclose()


@pytest.mark.asyncio
async def test_two_numbers_on_a_single_question_are_refused() -> None:
    from primer.model.ask_choices import ChoicesAnswerRefusedError

    sp = _FakeStorageProvider()
    await sp.get_storage(WorkspaceSession).create(_parked_session("s-1"))
    bus = InMemoryEventBus()
    await bus.initialize()
    try:
        inbox = ChannelInbox(event_bus=bus, storage_provider=sp)
        events = bus.subscribe()
        with pytest.raises(ChoicesAnswerRefusedError) as exc_info:
            await inbox.handle_response(_inbox_env("1, 2"))
        assert "single" in exc_info.value.notice
        assert await _nothing_on(events)
    finally:
        await bus.aclose()


@pytest.mark.asyncio
async def test_a_plain_question_still_relays_free_text_untouched() -> None:
    """No choices on the park: the reply passes through exactly as today (a string)."""
    now = datetime.datetime.now(datetime.timezone.utc)
    sp = _FakeStorageProvider()
    sess = WorkspaceSession(
        id="s-1", workspace_id="ws-1",
        binding=AgentSessionBinding(kind="agent", agent_id="agt"),
        status=SessionStatus.RUNNING, created_at=now,
        parked_status="parked", parked_at=now,
        parked_state={
            "tool_call_id": "tc-1",
            "yielded": {"tool_name": "ask_user", "event_key": "ask_user:s-1:tc-1",
                        "resume_metadata": {"prompt": "anything?"}},
        },
    )
    await sp.get_storage(WorkspaceSession).create(sess)
    bus = InMemoryEventBus()
    await bus.initialize()
    try:
        inbox = ChannelInbox(event_bus=bus, storage_provider=sp)
        events = bus.subscribe()
        await inbox.handle_response(_inbox_env("42"))
        event = await _next_ask_event(events)
        assert event.payload["response"] == "42"
    finally:
        await bus.aclose()


def _ask_count(token: str) -> float:
    import primer.observability.metrics as m

    return m.registry.get_sample_value(
        "gate_respond_total", {"kind": "ask_user", "gate_token": token},
    ) or 0.0


@pytest.mark.asyncio
async def test_a_refused_reply_is_not_counted_as_a_response() -> None:
    """The gate counter counts accepted replies only: a refused reply leaves
    it unchanged, so a no-answer is not a decision in the metric."""
    from primer.model.ask_choices import ChoicesAnswerRefusedError
    from primer.observability import metrics as m

    sp = _FakeStorageProvider()
    await sp.get_storage(WorkspaceSession).create(
        _parked_session("s-1", allow_other=False)
    )
    bus = InMemoryEventBus()
    await bus.initialize()
    m.reset_for_test()
    try:
        inbox = ChannelInbox(event_bus=bus, storage_provider=sp)
        events = bus.subscribe()
        with pytest.raises(ChoicesAnswerRefusedError):
            await inbox.handle_response(_inbox_env("teal, please"))
        assert await _nothing_on(events)
        assert _ask_count("absent") == 0.0
    finally:
        m.reset_for_test()
        await bus.aclose()


@pytest.mark.asyncio
async def test_an_accepted_reply_is_counted_once() -> None:
    from primer.observability import metrics as m

    sp = _FakeStorageProvider()
    await sp.get_storage(WorkspaceSession).create(_parked_session("s-1"))
    bus = InMemoryEventBus()
    await bus.initialize()
    m.reset_for_test()
    try:
        inbox = ChannelInbox(event_bus=bus, storage_provider=sp)
        events = bus.subscribe()
        await inbox.handle_response(_inbox_env("2"))
        assert await _next_ask_event(events)
        assert _ask_count("absent") == 1.0
    finally:
        m.reset_for_test()
        await bus.aclose()


async def _next_ask_event(events) -> object:
    import asyncio

    for _ in range(5):
        event = await asyncio.wait_for(anext(events), timeout=1.0)
        if event.event_key != "events_appended":
            return event
    raise AssertionError("no ask_user event published")


async def _nothing_on(events) -> bool:
    import asyncio

    try:
        await asyncio.wait_for(anext(events), timeout=0.2)
    except (StopAsyncIteration, TimeoutError):
        return True
    return False
