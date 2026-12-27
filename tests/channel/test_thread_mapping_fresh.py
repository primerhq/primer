"""A new thread fires the channel trigger and binds the session."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from primer.channel.correlation import CorrelationStore
from primer.channel.event_dispatch import ChannelEventRouter
from primer.channel.reply_binding import SESSION_REPLY_BINDING_KEY
from primer.model.channel import ChannelProviderType
from primer.model.channel_event import (
    ChannelEvent,
    EventSender,
    NormalizedEventType,
)
from primer.model.envelope import RELAY_EVERY_TURN_KEY
from primer.model.trigger import ChannelTriggerConfig, ExplicitReplyTarget, Trigger
from primer.model.workspace_session import (
    AgentSessionBinding,
    SessionStatus,
    WorkspaceSession,
)
from primer.trigger.dispatch import FireResult
from primer.trigger.subscribers import DispatchDeps
from tests.conftest import _FakeStorageProvider
from tests._support.channel_rows import telegram_channel as _channel


def _event() -> ChannelEvent:
    return ChannelEvent(
        provider=ChannelProviderType.TELEGRAM, provider_id="cp-1",
        event_id="ev-3", type=NormalizedEventType.MESSAGE_POSTED,
        occurred_at=datetime.now(UTC), channel_id="ch-1", surface="thread",
        thread_anchor="thr-new", sender=EventSender(external_id="u1"),
        text="start something",
    )


def _dm_event() -> ChannelEvent:
    return ChannelEvent(
        provider=ChannelProviderType.TELEGRAM, provider_id="cp-1",
        event_id="ev-4", type=NormalizedEventType.MESSAGE_POSTED,
        occurred_at=datetime.now(UTC), channel_id="ch-1", surface="dm",
        thread_anchor=None, sender=EventSender(external_id="u9"),
        text="start something",
    )


async def _seed(sp, *, interactive: bool):
    await sp.get_storage(Trigger).create(Trigger(
        id="tr-1", slug="ch-trigger", name="Channel",
        config=ChannelTriggerConfig(
            provider_id="cp-1", channel_id="ch-1", interactive=interactive,
        ),
        created_at=datetime.now(UTC),
    ))
    await sp.get_storage(WorkspaceSession).create(WorkspaceSession(
        id="s-new", workspace_id="w1",
        binding=AgentSessionBinding(agent_id="ag1"),
        status=SessionStatus.RUNNING, created_at=datetime.now(UTC),
    ))


async def _fire_once(sp):
    async def _fake_fire(*, trigger_id, scheduled_for, deps, extra_context=None):
        return FireResult(
            fire_id="fire-1",
            results=[{"ok": True, "skipped": False, "artefact_id": "s-new"}],
        )

    return ChannelEventRouter(
        storage_provider=sp,
        correlation_store=CorrelationStore(sp),
        fire_deps=DispatchDeps(storage_provider=sp, claim_engine=None),
        event_bus=None,
        fire_trigger=_fake_fire,
    )


async def test_fresh_thread_maps_and_stamps_the_reply_binding():
    sp = _FakeStorageProvider()
    await _seed(sp, interactive=True)
    outcome = await (await _fire_once(sp)).route_event(
        event=_event(), channel=_channel(),
    )

    assert outcome.kind == "fired"
    assert outcome.session_id == "s-new"

    record = await CorrelationStore(sp).lookup("ch-1", "thr-new")
    assert record is not None
    assert record.session_id == "s-new"
    assert record.tool_call_id is None

    row = await sp.get_storage(WorkspaceSession).get("s-new")
    assert row.metadata[SESSION_REPLY_BINDING_KEY] == {
        "channel_id": "ch-1", "anchor": "thr-new", "quiet": False,
    }
    assert row.metadata[RELAY_EVERY_TURN_KEY] is True


async def test_non_interactive_trigger_ingests_silently():
    """interactive=false suppresses the relay entirely."""
    sp = _FakeStorageProvider()
    await _seed(sp, interactive=False)
    await (await _fire_once(sp)).route_event(
        event=_event(), channel=_channel(),
    )
    row = await sp.get_storage(WorkspaceSession).get("s-new")
    assert RELAY_EVERY_TURN_KEY not in row.metadata
    assert row.metadata[SESSION_REPLY_BINDING_KEY]["quiet"] is True


async def test_a_dm_maps_on_its_dm_anchor_with_no_thread_reply_anchor():
    """The DM anchor is a thread for MAPPING purposes only.

    The reply binding keeps anchor=None so the adapter posts to the DM
    channel root instead of trying to resolve 'dm:u9' as a platform thread.
    """
    sp = _FakeStorageProvider()
    await _seed(sp, interactive=True)
    outcome = await (await _fire_once(sp)).route_event(
        event=_dm_event(), channel=_channel(),
    )
    assert outcome.kind == "fired"
    record = await CorrelationStore(sp).lookup("ch-1", "dm:u9")
    assert record is not None
    assert record.session_id == "s-new"
    row = await sp.get_storage(WorkspaceSession).get("s-new")
    assert row.metadata[SESSION_REPLY_BINDING_KEY]["anchor"] is None


@pytest.mark.parametrize(
    ("surface", "thread", "reply_target", "interactive", "posted"),
    [
        ("thread", "thr-new", None, True, [True, True, False]),
        ("dm", None, None, True, [True, True, False]),
        ("channel", None, None, True, [False, False, False]),
        ("channel", None, "source_room", True, [True, True, True]),
        ("thread", "thr-new", "none", True, [False, False, False]),
        ("thread", "thr-new", ExplicitReplyTarget(channel_id="ch-2", quiet=True), True, [False, False, False]),
        ("thread", "thr-new", None, False, [False, False, False]),
    ],
    ids=[
        "a thread", "a dm", "a room message", "a room message with a reply target", "no reply", "a quiet target",
        "a silent ingest",
    ],
)
async def test_the_fire_is_told_whose_answers_are_posted(surface, thread, reply_target, interactive, posted):
    """The mark goes on the row at its creation, so the first turn cannot run without it. One message can start several
    sessions: the conversation is the first one's that is there, and a start that failed is none.
    """
    sp = _FakeStorageProvider()
    await _seed(sp, interactive=interactive)
    asked = []

    async def _fake_fire(*, trigger_id, scheduled_for, deps, extra_context=None):
        failed, made = {"ok": False, "artefact_id": None}, {"ok": True, "skipped": False, "artefact_id": "s-new"}
        sub = SimpleNamespace(id="s1", reply_target=reply_target)
        asked.extend(deps.posts_answers(results, sub) for results in ([], [failed], [failed, made]))
        return FireResult(fire_id="fire-1", results=[])

    router = ChannelEventRouter(
        storage_provider=sp, correlation_store=CorrelationStore(sp),
        fire_deps=DispatchDeps(storage_provider=sp, claim_engine=None), event_bus=None, fire_trigger=_fake_fire,
    )
    await router.route_event(
        event=_event().model_copy(update={"surface": surface, "thread_anchor": thread}), channel=_channel(),
    )

    assert asked == posted
