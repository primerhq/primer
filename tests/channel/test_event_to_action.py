"""A channel event goes through the router to the action its rule names, or resumes the gate its thread waits on.

The events are built already normalized and go straight into ``ChannelEventRouter.route_event`` (there is no endpoint
that injects one). Storage is a real SQLite file, and ``fire_trigger`` and the action dispatchers run for real.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

# Importing the action dispatcher modules registers them under their kind.
import primer.trigger.subscribers.agent_fresh_session  # noqa: F401
from primer.model.access import Access
from primer.channel.correlation import CorrelationStore
from primer.channel.event_dispatch import ChannelEventRouter
from primer.channel.reply_binding import (
    SESSION_REPLY_BINDING_KEY,
    resolve_reply_binding,
)
from primer.model.agent import Agent, AgentModel
from primer.model.channel import (
    Channel,
    ChannelProviderType,
    TelegramChannelConfig,
)
from primer.model.channel_event import (
    ChannelEvent,
    EventSender,
    NormalizedEventType,
)
from primer.model.event_matcher import EventMatcher
from primer.model.principal import PrincipalRef
from primer.model.provider import SqliteConfig
from primer.model.storage import Op, OffsetPage
from primer.model.user import User
from primer.model.trigger import (
    AgentFreshSubConfig,
    ChannelTriggerConfig,
    Subscription,
    Trigger,
)
from primer.model.workspace import (
    Workspace,
    WorkspaceChannelLink,
    WorkspaceRuntimeMeta,
)
from primer.model.workspace_session import WorkspaceSession
from primer.storage.q import Q
from primer.storage.sqlite import SqliteStorageProvider
from primer.trigger.subscribers import DispatchDeps
from tests._support.fake_bus import RecordingBus as _RecordingBus
from tests._support.fake_workspaces import NoopWorkspace as _NoopWorkspace


# ---------------------------------------------------------------------------
# Doubles: a recording bus + a no-op claim engine / scheduler / registry.
# The action dispatchers run for real; only the out-of-process side-effects
# (claim pulse, worker enqueue, workspace slot) are stubbed.
# ---------------------------------------------------------------------------


class _FakeClaimEngine:
    async def upsert(self, kind, entity_id, *, priority=100, next_attempt_at=None):
        return None


class _FakeScheduler:
    async def enqueue(self, sid: str) -> None:
        return None


class _NoopWorkspaceRegistry:
    def get(self, workspace_id: str) -> Any | None:
        return None

    async def get_workspace(self, workspace_id: str) -> _NoopWorkspace:
        # The session factory allocates the on-disk session slot via
        # get_workspace(...).start_session(...). Hand back a stub so the
        # agent-fresh dispatcher completes and the session row is created.
        return _NoopWorkspace()


async def _provider(tmp_path: Path, async_closers) -> SqliteStorageProvider:
    p = SqliteStorageProvider(SqliteConfig(path=tmp_path / "e2a.sqlite"))
    await p.initialize()
    async_closers.push_async_callback(p.aclose)
    return p


async def _seed_agent(p) -> Agent:
    agent = Agent(
        access=Access(public=True),  # the fire runs as the subscription's owner (none here): public agents only
        id="ag-e2a",
        description="event-to-action agent",
        model=AgentModel(profile_id="prov--model"),
    )
    await p.get_storage(Agent).create(agent)
    return agent


#: The person who set the rule up. A fire runs as the trigger's and the subscription's owner and is refused when either lost access:
#: the tests seed the rows the way a real user's saves leave them, owned by that user.
OWNER = PrincipalRef(type="user", id="u-e2a", display="e2a", role="user", source="local", user_id="u-e2a")
OWNED = Access(owners=[OWNER.id])


async def _seed_owner(p) -> None:
    await p.get_storage(User).create(User(id=OWNER.id, username="e2a", created_at=datetime.now(timezone.utc), role="user"))


async def _seed_channel(p) -> Channel:
    ch = Channel(
        id="ch-e2a",
        provider_id="cp-e2a",
        provider=ChannelProviderType.TELEGRAM,
        external_id="555",
        # The room starts sessions: a binding that starts one does not fire in a room whose chats.enabled is false.
        config=TelegramChannelConfig(
            chats={"enabled": True},
        ),
        access=OWNED,
    )
    await p.get_storage(Channel).create(ch)
    return ch


async def _seed_workspace(p, ws_id: str, *, reply_channel_id: str | None = None) -> Workspace:
    ws = Workspace(
        id=ws_id,
        template_id="t-e2a",
        provider_id="p-e2a",
        created_at=datetime.now(timezone.utc),
        runtime_meta=WorkspaceRuntimeMeta(url="ws://127.0.0.1:5959/", token=SecretStr("t")),
        reply_binding=WorkspaceChannelLink(channel_id=reply_channel_id) if reply_channel_id else None,
        access=OWNED,
    )
    await p.get_storage(Workspace).create(ws)
    return ws


def _build_router(p, store, *, bus) -> ChannelEventRouter:
    deps = DispatchDeps(
        storage_provider=p,
        claim_engine=_FakeClaimEngine(),
        scheduler=_FakeScheduler(),
        workspace_registry=_NoopWorkspaceRegistry(),
        event_bus=bus,
    )
    return ChannelEventRouter(
        storage_provider=p,
        correlation_store=store,
        fire_deps=deps,
        event_bus=bus,
    )


def _command_event(
    *, channel_id: str, command_name: str, text: str,
    thread_anchor: str | None, surface: str, event_id: str,
) -> ChannelEvent:
    return ChannelEvent(
        provider=ChannelProviderType.TELEGRAM,
        provider_id="cp-e2a",
        event_id=event_id,
        type=NormalizedEventType.COMMAND_INVOKED,
        occurred_at=datetime.now(timezone.utc),
        room_external_id="555",
        channel_id=channel_id,
        surface=surface,
        thread_anchor=thread_anchor,
        sender=EventSender(external_id="u-1", display_name="Cara"),
        text=text,
        command={"name": command_name, "args": ""},
    )


# ===========================================================================
# (1) command.invoked -> a session mapped to the source thread
# ===========================================================================


@pytest.mark.asyncio
async def test_command_event_starts_a_mapped_session(tmp_path: Path, async_closers) -> None:
    """A ``command.invoked`` event matching the binding's
    ``EventMatcher`` (command_name == "deploy") fires the channel
    trigger; the created session is mapped to the source
    ``(channel_id, thread_anchor)`` and carries a reply binding anchored
    there. A non-matching ``status`` command creates no
    session.
    """
    p = await _provider(tmp_path, async_closers)
    await _seed_owner(p)
    agent = await _seed_agent(p)
    ch = await _seed_channel(p)
    store = CorrelationStore(p)

    ws = await _seed_workspace(p, "ws-e2a-map", reply_channel_id=ch.id)

    await p.get_storage(Trigger).create(Trigger(
        id="trg-e2a", slug="evt-mapped-session", name="mapped-session rule",
        config=ChannelTriggerConfig(provider_id="cp-e2a", channel_id=ch.id),
        owner=OWNER, access=OWNED,
        created_at=datetime.now(timezone.utc)))
    await p.get_storage(Subscription).create(Subscription(
        id="sub-e2a", trigger_id="trg-e2a",
        config=AgentFreshSubConfig(workspace_id=ws.id, agent_id=agent.id),
        payload_template="{{ event.text }}",
        event_matcher=EventMatcher(
            event_type=NormalizedEventType.COMMAND_INVOKED,
            command_name="deploy",
        ),
        parallelism="queue",
        enabled=True,
        owner=OWNER,
        created_at=datetime.now(timezone.utc)))

    bus = _RecordingBus()
    router = _build_router(p, store, bus=bus)

    # ----- matching command -> one session, mapped to the thread -----
    await router.route_event(
        event=_command_event(
            channel_id=ch.id, command_name="deploy", text="deploy now",
            thread_anchor="thr-e2a", surface="thread", event_id="ev-deploy",
        ),
        channel=ch,
    )

    sessions = (await p.get_storage(WorkspaceSession).find(
        None, OffsetPage(offset=0, length=50),
    )).items
    assert len(sessions) == 1, f"expected exactly one session; got {sessions}"
    session = sessions[0]

    # (a) the thread is mapped to it.
    record = await store.lookup(ch.id, "thr-e2a")
    assert record is not None, "the thread must map to the created session"
    assert record.kind == "session"
    assert record.session_id == session.id

    # (b) the outbound half: the session replies into that same thread.
    binding = (session.metadata or {}).get(SESSION_REPLY_BINDING_KEY)
    assert binding is not None, "the session must carry a reply binding"
    assert binding["channel_id"] == ch.id
    assert binding["anchor"] == "thr-e2a"

    # (c) a non-matching command creates NO session.
    await router.route_event(
        event=_command_event(
            channel_id=ch.id, command_name="status", text="status",
            thread_anchor="thr-e2a-2", surface="thread",
            event_id="ev-status",
        ),
        channel=ch,
    )
    after = (await p.get_storage(WorkspaceSession).find(
        None, OffsetPage(offset=0, length=50),
    )).items
    assert len(after) == 1, (
        "a non-matching command must not create a session; "
        f"got {len(after)} sessions"
    )


# ===========================================================================
# (2) command.invoked -> agent_fresh_session: session + reply binding
# ===========================================================================


@pytest.mark.asyncio
async def test_command_event_starts_session_with_reply_binding(
    tmp_path: Path, async_closers,
) -> None:
    """A matching ``command.invoked`` event fires an
    ``agent_fresh_session`` binding; a session is created attributed to
    the subscription and its resolved reply binding names the
    subscription's ``reply_target`` channel.
    """
    p = await _provider(tmp_path, async_closers)
    await _seed_owner(p)
    agent = await _seed_agent(p)
    ch = await _seed_channel(p)
    store = CorrelationStore(p)

    # The workspace carries a standing reply binding to the source channel;
    # the subscription's reply_target names the same channel. The created
    # session's resolved reply binding must agree with that target.
    ws = await _seed_workspace(p, "ws-e2a", reply_channel_id=ch.id)

    await p.get_storage(Trigger).create(Trigger(
        id="trg-e2a-sess", slug="evt-fresh-session", name="fresh-session rule",
        config=ChannelTriggerConfig(provider_id="cp-e2a", channel_id=ch.id),
        owner=OWNER, access=OWNED,
        created_at=datetime.now(timezone.utc)))
    await p.get_storage(Subscription).create(Subscription(
        id="sub-e2a-sess", trigger_id="trg-e2a-sess",
        config=AgentFreshSubConfig(workspace_id=ws.id, agent_id=agent.id),
        payload_template="{{ event.text }}",
        event_matcher=EventMatcher(
            event_type=NormalizedEventType.COMMAND_INVOKED,
            command_name="deploy",
        ),
        reply_target={"channel_id": ch.id},
        parallelism="queue",
        enabled=True,
        owner=OWNER,
        created_at=datetime.now(timezone.utc)))

    bus = _RecordingBus()
    router = _build_router(p, store, bus=bus)

    await router.route_event(
        event=_command_event(
            channel_id=ch.id, command_name="deploy", text="run a check",
            thread_anchor=None, surface="channel", event_id="ev-sess",
        ),
        channel=ch,
    )

    sessions = p.get_storage(WorkspaceSession)
    page = await sessions.find(
        Q(WorkspaceSession)
        .where_op("metadata.subscription_id", Op.EQ, "sub-e2a-sess").build(),
        OffsetPage(offset=0, length=50),
    )
    assert len(page.items) == 1, (
        f"expected one session for the fired binding; got {len(page.items)}"
    )
    session = page.items[0]

    sub = await p.get_storage(Subscription).get("sub-e2a-sess")
    binding = await resolve_reply_binding(session, storage_provider=p)
    assert binding is not None, "session must resolve a reply binding"
    assert binding.channel_id == sub.reply_target.channel_id, (
        "the session's reply binding must name the subscription's "
        f"reply_target channel; got {binding.channel_id!r} vs "
        f"{sub.reply_target.channel_id!r}"
    )


# ===========================================================================
# (3) a reply in a thread that waits on a question -> the gate, not the rules
# ===========================================================================


@pytest.mark.asyncio
async def test_a_reply_in_a_waiting_thread_resumes_the_gate_and_fires_no_rule(
    tmp_path: Path, async_closers,
) -> None:
    """A rule that just started a session does not fire again for a reply that a session correlation claims."""
    p = await _provider(tmp_path, async_closers)
    await _seed_owner(p)
    agent = await _seed_agent(p)
    ch = await _seed_channel(p)
    ws = await _seed_workspace(p, "ws-e2a-gate")
    store = CorrelationStore(p)
    await p.get_storage(Trigger).create(Trigger(
        id="trg-e2a-gate", slug="evt-gate", name="rule with a waiting thread",
        config=ChannelTriggerConfig(provider_id="cp-e2a", channel_id=ch.id),
        owner=OWNER, access=OWNED,
        created_at=datetime.now(timezone.utc)))
    await p.get_storage(Subscription).create(Subscription(
        id="sub-e2a-gate", trigger_id="trg-e2a-gate",
        config=AgentFreshSubConfig(workspace_id=ws.id, agent_id=agent.id),
        event_matcher=EventMatcher(event_type=NormalizedEventType.COMMAND_INVOKED, command_name="run"),
        parallelism="queue",
        enabled=True,
        owner=OWNER,
        created_at=datetime.now(timezone.utc)))

    bus = _RecordingBus()
    router = _build_router(p, store, bus=bus)
    fired = (
        Q(WorkspaceSession).where_op("metadata.subscription_id", Op.EQ, "sub-e2a-gate").build()
    )
    sessions = p.get_storage(WorkspaceSession)

    await router.route_event(
        event=_command_event(
            channel_id=ch.id, command_name="run", text="run a check",
            thread_anchor=None, surface="channel", event_id="ev-cmd",
        ),
        channel=ch,
    )
    assert len((await sessions.find(fired, OffsetPage(offset=0, length=50))).items) == 1
    assert bus.published == []

    await store.upsert_session(
        channel_id=ch.id, anchor="thr-gate", workspace_id=ws.id, session_id="sess-gate", tool_call_id="tc-gate")
    await router.route_event(
        event=ChannelEvent(
            provider=ChannelProviderType.TELEGRAM, provider_id="cp-e2a", event_id="ev-msg",
            type=NormalizedEventType.MESSAGE_POSTED, occurred_at=datetime.now(timezone.utc),
            room_external_id="555", channel_id=ch.id, surface="thread", thread_anchor="thr-gate",
            sender=EventSender(external_id="u-1", display_name="Cara"), text="go ahead",
        ),
        channel=ch,
    )

    # The durable wake's events hint and the reply key, nothing else.
    assert ("ask_user:sess-gate:tc-gate", {"response": "go ahead"}) in bus.published
    hints = [entry for entry in bus.published if entry[0] == "events_appended"]
    assert len(hints) == 1 and isinstance(hints[0][1].get("max_id"), int), bus.published
    assert len(bus.published) == 2, bus.published
    assert len((await sessions.find(fired, OffsetPage(offset=0, length=50))).items) == 1
