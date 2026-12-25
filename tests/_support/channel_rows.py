"""Channel rows, envelopes and channel registry fakes."""

from __future__ import annotations

from primer.channel.adapter import PromptEnvelope, ResponseEnvelope
from primer.channel.inbox import ChannelInbox
from primer.model.channel import Channel, ChannelProviderType, TelegramChannelConfig


def telegram_channel() -> Channel:
    return Channel(
        id="ch-1", provider_id="cp-1",
        provider=ChannelProviderType.TELEGRAM, external_id="777",
        config=TelegramChannelConfig(),
    )


def make_envelope(kind: str = "ask_user", **extra) -> PromptEnvelope:
    return PromptEnvelope(
        kind=kind,
        workspace_id="ws-1",
        session_id="sess-1",
        tool_call_id="tc-1",
        prompt="Do the thing",
        response_schema=None,
        choices=None,
        timeout_at_iso=None,
        **extra,
    )


class CapturingInbox(ChannelInbox):
    def __init__(self) -> None:
        self.received: list[ResponseEnvelope] = []
    async def handle_response(self, env: ResponseEnvelope) -> None:
        self.received.append(env)


class OneEntryRegistry:
    def __init__(self, entry) -> None:
        self._entry = entry

    def entry(self, provider_id):
        return self._entry
