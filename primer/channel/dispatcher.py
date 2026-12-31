"""Fan-out dispatch from one parked session to its channels."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import TYPE_CHECKING

from primer.channel.adapter import PromptEnvelope
from primer.common.answer_parts import plain_answer


if TYPE_CHECKING:
    from primer.api.registries.channel_registry import ChannelRegistry


logger = logging.getLogger(__name__)


class ChannelDispatcher:
    """Fans envelopes out to every channel associated with a workspace."""

    def __init__(self, *, registry: "ChannelRegistry") -> None:
        self._registry = registry

    async def dispatch_prompt(
        self, *, envelope: PromptEnvelope, session=None,
    ) -> list[dict]:
        """Post ``envelope`` to the session's reply binding (the workspace's when there is no session).

        The anchor goes on every post, except an ask_user on a SHARED anchor, which opens the session's own thread: one
        shared row would send a reply to the last writer (docs/dev/subsystems/channels.md).
        """
        if session is not None:
            binding, adapters = await self._registry.route_for_session(session)
        else:
            binding, adapters = await self._registry.route_for_workspace(envelope.workspace_id)
        if not adapters:
            return []
        # A channel cannot draw an answer's parts. An approval stays as written: it must show the call as it is.
        if envelope.kind != "tool_approval":
            envelope = replace(envelope, prompt=plain_answer(envelope.prompt))
        anchor = getattr(binding, "anchor", None)
        shared = bool(getattr(binding, "shared_anchor", False))
        if anchor and not envelope.thread_anchor and not (shared and envelope.kind == "ask_user"):
            envelope = replace(envelope, thread_anchor=anchor)

        async def _one(adapter) -> dict:
            try:
                return await adapter.post_prompt(envelope)
            except Exception as exc:
                logger.warning(
                    "channel dispatcher: adapter raised on %s/%s: %s",
                    envelope.kind, envelope.tool_call_id, exc,
                )
                return {"error": str(exc)}

        results = await asyncio.gather(
            *[_one(a) for a in adapters],
            return_exceptions=False,
        )
        return list(results)


__all__ = ["ChannelDispatcher"]
