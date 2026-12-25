"""A gate goes out on the workspace's channel and the channel's reply comes back as the session's wake.

The real app with its lifespan on a SQLite file, and a NullChannelAdapter behind the Slack factory: the registry, the
dispatcher, the inbox and the event bus are the ones the app wires.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest

from primer.api.app import create_app
from primer.api.config import AppConfig
from primer.channel.adapter import PromptEnvelope, ResponseEnvelope
from primer.channel.factory import clear_factories_for_tests, register_adapter_factory
from primer.channel.null_adapter import NullChannelAdapter
from primer.model.channel import Channel, ChannelProvider, ChannelProviderType, SlackChannelProviderConfig
from primer.model.provider import SqliteConfig, StorageProviderConfig, StorageProviderType
from primer.model.scheduler import InMemorySchedulerConfig, RuntimeMode, SchedulerProviderConfig, SchedulerProviderType
from primer.model.workspace import Workspace, WorkspaceChannelLink, WorkspaceRuntimeMeta


@pytest.fixture
def built_adapters():
    """The adapters the Slack factory built during one test."""
    built: list[NullChannelAdapter] = []

    async def _factory(provider, channel, inbox, **_kw):
        adapter = NullChannelAdapter()
        built.append(adapter)
        return adapter

    clear_factories_for_tests()
    register_adapter_factory(ChannelProviderType.SLACK, _factory)
    yield built
    clear_factories_for_tests()


def _workspace(workspace_id: str, channel_id: str | None) -> Workspace:
    return Workspace(
        id=workspace_id, template_id="tpl", provider_id="wp", created_at=datetime.now(UTC),
        runtime_meta=WorkspaceRuntimeMeta(url="ws://localhost:5959", token="runtime-token"),
        channel_association=WorkspaceChannelLink(channel_id=channel_id) if channel_id else None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "answer"),
    [("ask_user", {"response": "forty-two"}), ("tool_approval", {"decision": "approved", "reason": "looks fine"})],
    ids=["a question", "an approval"],
)
async def test_a_gate_reaches_the_bound_channel_and_the_reply_wakes_the_session(
    tmp_path: Path, built_adapters, kind: str, answer: dict,
) -> None:
    app = create_app(AppConfig(
        runtime_mode=RuntimeMode.API,
        db=StorageProviderConfig(provider=StorageProviderType.SQLITE, config=SqliteConfig(path=tmp_path / "app.sqlite")),
        scheduler=SchedulerProviderConfig(provider=SchedulerProviderType.IN_MEMORY, config=InMemorySchedulerConfig()),
    ))
    async with app.router.lifespan_context(app):
        sp = app.state.storage_provider
        await sp.get_storage(ChannelProvider).create(ChannelProvider(
            id="cp-1", provider=ChannelProviderType.SLACK,
            config=SlackChannelProviderConfig(app_token="xapp-test-token", bot_token="xoxb-test-token"),
        ))
        await sp.get_storage(Channel).create(Channel(
            id="ch-1", provider_id="cp-1", provider=ChannelProviderType.SLACK, external_id="C0123ABC456",
        ))
        await sp.get_storage(Workspace).create(_workspace("ws-bound", "ch-1"))
        await sp.get_storage(Workspace).create(_workspace("ws-unbound", None))

        def prompt(workspace_id: str) -> PromptEnvelope:
            return PromptEnvelope(
                kind=kind, workspace_id=workspace_id, session_id="sess-1", tool_call_id="tc-1", prompt="May I go on?",
                response_schema=None, choices=None, timeout_at_iso=None,
            )

        results = await app.state.channel_dispatcher.dispatch_prompt(envelope=prompt("ws-bound"))

        assert len(built_adapters) == 1
        (posted,) = built_adapters[0].posted
        assert (posted.kind, posted.workspace_id, posted.session_id, posted.tool_call_id, posted.prompt) == (
            kind, "ws-bound", "sess-1", "tc-1", "May I go on?",
        )
        assert len(results) == 1 and results[0].get("posted") is True and results[0].get("kind") == kind, results

        # A workspace bound to no channel gets nothing, and no adapter is built for it.
        assert await app.state.channel_dispatcher.dispatch_prompt(envelope=prompt("ws-unbound")) == []
        assert len(built_adapters) == 1

        subscription = app.state.event_bus.subscribe()
        seen = []

        async def _until_the_reply_key():
            async for event in subscription:
                seen.append(event)
                if event.event_key == f"{kind}:sess-1:tc-1":
                    return event
            return None

        try:
            await app.state.channel_inbox.handle_response(ResponseEnvelope(
                kind=kind, workspace_id="ws-bound", session_id="sess-1", tool_call_id="tc-1",
                **{"response": None, "decision": None, "reason": None, **answer},
            ))
            reply = await asyncio.wait_for(_until_the_reply_key(), timeout=2.0)
        finally:
            await subscription.aclose()

        assert reply is not None, seen
        assert {key: reply.payload.get(key) for key in answer} == answer
        # An approval's payload never carries the question's ``response`` field.
        assert ("response" in reply.payload) is (kind == "ask_user")
        # The durable wake's hint goes out before the reply key, once.
        hints = [e for e in seen if e.event_key == "events_appended"]
        assert len(hints) == 1 and isinstance(hints[0].payload.get("max_id"), int), [(e.event_key, e.payload) for e in seen]
