"""Register the Discord adapter factory + install gateway handlers."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import discord
from discord import app_commands

from primer.channel.retirement import ListenerCallbacks, finish_cleanup, retry_cleanup
from primer.channel.discord.adapter import DiscordChannelAdapter
from primer.channel.discord.connection import DISCORD_CONNECTIONS
from primer.channel.discord.views import (
    LEGACY_REJECT_MODAL_CUSTOM_ID_PREFIX,
    REJECT_MODAL_CUSTOM_ID_PREFIX,
    build_reject_modal,
    decode_custom_id_with_gate,
)
from primer.channel.adapter import BoundedDict, refusal_notice
from primer.channel.factory import register_adapter_factory
from primer.model.channel import (
    Channel, ChannelProvider, ChannelProviderType,
)


logger = logging.getLogger(__name__)


_HANDLERS_INSTALLED: set[str] = set()
# A closed connection takes its handlers with it, so the next connection of the provider gets them again (W8).
DISCORD_CONNECTIONS.on_close = lambda provider_id: _HANDLERS_INSTALLED.discard(provider_id)


async def _route_channel_event(
    adapter: Any, provider_id: str, message: "discord.Message",
) -> bool:
    """Normalize a fresh inbound Discord message and, when a channel-trigger
    rule matches it, fire that rule.

    Returns ``True`` iff a rule matched and was dispatched - in which case the
    caller MUST skip the legacy chat-surface dispatch, so the message is not
    delivered twice (once as a rule action, once as a default chat message).
    Returns ``False`` for correlated replies and unmatched messages, leaving
    the caller's chat dispatch to own delivery.

    Builds the small dict envelope ``{"type": "message", "payload": {...}}`` the
    provider :class:`DiscordEventNormalizer` consumes (so the normalizer stays
    SDK-free) - deriving the channel ``kind`` discriminator from the runtime
    ``discord`` channel type. Best effort: any failure is logged and swallowed
    (returning ``False``) so it never breaks the chat-surface dispatch."""
    router = adapter._inbound_router()
    if router is None:
        return False
    try:
        from primer.channel.discord.normalizer import DiscordEventNormalizer

        ch = message.channel
        if isinstance(ch, discord.Thread):
            ch_kind = "thread"
            parent_id = getattr(ch, "parent_id", None)
        elif isinstance(ch, discord.DMChannel):
            ch_kind = "dm"
            parent_id = None
        else:
            ch_kind = "text"
            parent_id = None
        author = message.author
        # mentions_bot: True only when the bot user is named directly;
        # @everyone / @here and role mentions never appear in
        # ``message.mentions`` (they live in mention_everyone /
        # mention_roles), so they cannot count. A missing client or bot
        # user (before initialize()) is False.
        client = getattr(adapter, "_client", None)
        bot_user = getattr(client, "user", None) if client is not None else None
        bot_id = getattr(bot_user, "id", None) if bot_user is not None else None
        mentions = getattr(message, "mentions", None) or []
        mentions_bot = bool(
            bot_id is not None
            and any(getattr(u, "id", None) == bot_id for u in mentions)
        )
        # The sender's guild role ids as strings, without @everyone (its id
        # is the guild's own id). A DM sender is a bare User and has no
        # roles attribute, so a DM carries an empty list.
        guild_id = getattr(getattr(message, "guild", None), "id", None)
        roles: list[str] = []
        for role in (getattr(author, "roles", None) or []):
            role_id = getattr(role, "id", None)
            if role_id is None:
                continue
            if guild_id is not None and str(role_id) == str(guild_id):
                continue
            roles.append(str(role_id))
        payload = {
            "id": message.id,
            "content": message.content or "",
            "mentions_bot": mentions_bot,
            "author": {
                "id": getattr(author, "id", None) if author else None,
                "name": getattr(author, "name", None) if author else None,
                "display_name": getattr(author, "display_name", None)
                if author
                else None,
                "bot": bool(getattr(author, "bot", False)) if author else False,
                "roles": roles,
            },
            "channel": {
                "id": getattr(ch, "id", None),
                "kind": ch_kind,
                "parent_id": parent_id,
            },
        }
        normalizer = DiscordEventNormalizer(provider_id=provider_id)
        event = await normalizer.normalize({"type": "message", "payload": payload})
        if event is None:
            return False
        media_parts = await adapter.collect_inbound_media(message)
        await router.route_event(
            event=event, channel=adapter._channel,
            media_parts=media_parts or None,
        )
        return True
    except Exception:  # noqa: BLE001 -- never break chat-surface dispatch
        logger.exception("discord: channel-event routing failed")
        return False


def _install_handlers(provider_id: str, client: Any, channel: Channel) -> None:
    if provider_id in _HANDLERS_INSTALLED:
        return
    _HANDLERS_INSTALLED.add(provider_id)
    # Bind SDK callbacks to the entry that installed them, including callbacks
    # the SDK has scheduled but has not yet started when this generation retires.
    entry = DISCORD_CONNECTIONS.entry(provider_id)
    callbacks = ListenerCallbacks()
    if entry is not None:
        entry.callbacks = callbacks
    # The reject modals opened on this connection, by custom id. discord.py hands a modal submit to the modal's on_submit
    # AND to on_interaction, so the fallback below decides only a modal this connection did not open: one left open
    # across a restart or a reconnect, which has no on_submit any more (W56c).
    opened_modals = BoundedDict()

    @callbacks.guard
    async def _on_interaction(interaction: discord.Interaction):
        data = interaction.data or {}
        custom_id = data.get("custom_id") if isinstance(data, dict) else None
        if not custom_id:
            return
        parsed = decode_custom_id_with_gate(custom_id)
        if parsed is None:
            return
        verb, ws, sid, tcid, gate_id = parsed
        # Approval buttons now live inside the session thread, so the
        # interaction's channel is the Thread; resolve the adapter via the
        # thread's parent channel (where the adapter is registered).
        ch = interaction.channel
        parent = getattr(ch, "parent_id", None)
        channel_id = str(parent) if parent else str(interaction.channel_id or "")
        if entry is None:
            return
        adapter = entry.adapters_by_channel_id.get(channel_id)

        if verb == "approve":
            if adapter is None:
                return
            # Discord drops any interaction not answered within ~3s, so the click is acknowledged with a DEFERRAL (nothing visible
            # changes), the decision is recorded, and only an ACCEPTED decision edits the message: the edit used to be the
            # acknowledgement and went out first, so a refused approval still read "Approved by".
            try:
                await interaction.response.defer()
            except Exception:
                logger.exception("discord: deferring the approve click failed")
            accepted = await adapter._handle_decision(
                workspace_id=ws, session_id=sid, tool_call_id=tcid,
                decision="approved", reason=None,
                user_id=interaction.user.id if interaction.user else None,
                gate_id=gate_id,
            )
            if not accepted:
                # Refused: the gate is routed to specific approvers, or the click is for an approval since replaced. Only the clicker is
                # told; the message is left as it is.
                try:
                    await interaction.followup.send(refusal_notice(accepted), ephemeral=True)
                except Exception:
                    logger.exception("discord: telling the clicker the approval is routed elsewhere failed")
                return
            try:
                await interaction.edit_original_response(
                    content=(
                        (interaction.message.content or "")
                        + "\n\n✓ Approved by <@" + str(interaction.user.id) + ">"
                    ),
                    view=None,
                )
            except Exception:
                logger.exception("discord: edit_original_response failed")
            return

        if verb == "reject":
            if adapter is None:
                return
            # Capture the original message now; modal-submit interactions
            # don't carry it, and we want to strip the buttons afterwards.
            original_message = interaction.message

            @callbacks.guard
            async def _on_modal_submit(submitted: discord.Interaction, reason_text: str):
                # Defer the modal submission first (3s window), then record the
                # decision. Only an ACCEPTED rejection is confirmed to the clicker
                # and strips the buttons on the original message.
                try:
                    await submitted.response.defer(ephemeral=True)
                except Exception:
                    logger.exception("discord: modal ack failed")
                accepted = await adapter._handle_decision(
                    workspace_id=ws, session_id=sid, tool_call_id=tcid,
                    decision="rejected", reason=reason_text or None,
                    user_id=submitted.user.id if submitted.user else None,
                    gate_id=gate_id,
                )
                if not accepted:
                    # Refused: the gate is routed to specific approvers, or the click is for an approval since replaced. Say so; the original
                    # message is left as it is.
                    try:
                        await submitted.followup.send(refusal_notice(accepted), ephemeral=True)
                    except Exception:
                        logger.exception("discord: telling the clicker the rejection is routed elsewhere failed")
                    return
                try:
                    await submitted.followup.send("✗ Rejection recorded.", ephemeral=True)
                except Exception:
                    logger.exception("discord: modal confirmation failed")
                try:
                    if original_message is not None:
                        note = (
                            "\n\n✗ Rejected by <@"
                            + str(submitted.user.id if submitted.user else "")
                            + ">"
                        )
                        if reason_text:
                            note += ": " + reason_text
                        await original_message.edit(
                            content=(original_message.content or "") + note,
                            view=None,
                        )
                except Exception:
                    logger.exception("discord: reject edit_message failed")

            modal = build_reject_modal(
                ws=ws, sid=sid, tcid=tcid, on_submit=_on_modal_submit, gate_id=gate_id,
            )
            opened_modals[modal.custom_id] = True
            await interaction.response.send_modal(modal)
            return

        # Modal-submit interactions arrive here too. One this connection opened is decided by its on_submit closure
        # above; this branch decides only a modal with no closure (opened before a restart or a reconnect).
        if (
            verb in (REJECT_MODAL_CUSTOM_ID_PREFIX, LEGACY_REJECT_MODAL_CUSTOM_ID_PREFIX)
            and adapter is not None and custom_id not in opened_modals
        ):
            # Defensive fallback — pull reason from components.
            comps = interaction.data.get("components") or []
            reason = ""
            for row in comps:
                for c in (row or {}).get("components", []):
                    if c.get("custom_id") == "reason" or c.get("type") == 4:
                        reason = c.get("value") or reason
            accepted = await adapter._handle_decision(
                workspace_id=ws, session_id=sid, tool_call_id=tcid,
                decision="rejected", reason=reason or None,
                user_id=interaction.user.id if interaction.user else None,
                gate_id=gate_id,
            )
            if not accepted:
                try:
                    await interaction.response.send_message(refusal_notice(accepted), ephemeral=True)
                except Exception:
                    logger.exception("discord: telling the clicker the rejection is routed elsewhere failed")

    @callbacks.guard
    async def _on_message(message: discord.Message):
        if message.author and message.author.bot:
            return
        if entry is None:
            return
        in_thread = isinstance(message.channel, discord.Thread)
        if in_thread:
            thread_id = message.channel.id
            parent_id = str(message.channel.parent_id or "")
            adapter = entry.adapters_by_channel_id.get(parent_id)
            if adapter is None:
                return
            # A reply to an OPEN question: the thread's row names the ask_user gate (tool_call_id set) that the prompt posted into this
            # thread parked on. The store is the authoritative source. A row with no gate is just the thread's mapping to its session: such
            # a reply is the next message of that session and goes to the router below, which steers it (ticket 01a16e37-a555: it used to
            # be taken for an answer, published to a key nothing waits on, and the mapping deleted, so the next message started a new session).
            sp = getattr(adapter, "_sp", None)
            if sp is not None:
                from primer.channel.correlation import CorrelationStore
                try:
                    rec = await CorrelationStore(sp).lookup(
                        adapter._channel.id, str(thread_id),
                    )
                except Exception:
                    rec = None
                if rec is not None and rec.kind == "session" and rec.tool_call_id:
                    relayed = await adapter._handle_text_reply(
                        workspace_id=rec.workspace_id,
                        session_id=rec.session_id,
                        tool_call_id=rec.tool_call_id,
                        text=message.content or "",
                        user_id=message.author.id if message.author else None,
                        gate_id=getattr(rec, "gate_id", None),
                    )
                    if not relayed:
                        # The question was replaced since this thread's prompt: the reply answered nothing. Tell the person (best effort).
                        try:
                            await message.reply(refusal_notice(relayed))
                        except Exception:
                            logger.exception("discord: could not send the stale-question notice")
                        if getattr(relayed, "keep_open", False):
                            # The reply was not an answer (a choices question): the question is still
                            # open, so its gate stays and the next reply reaches it.
                            return
                    # One reply answers one question (or finds it replaced): only the gate is cleared, so the thread stays mapped to its
                    # session and the next reply steers it. Only THAT gate: a newer question asked since is left open (W56h).
                    try:
                        await CorrelationStore(sp).clear_gate(
                            adapter._channel.id, str(thread_id), rec.tool_call_id,
                        )
                    except Exception:
                        logger.warning("discord: clearing the answered question of thread %s failed", thread_id, exc_info=True)
                    return
            if getattr(adapter, "_sp", None) is None:
                return
            # Every inbound message is a routed event (S6 section 5): the router steers the session the thread is mapped to, or fires the
            # channel triggers that create one.
            await _route_channel_event(adapter, provider_id, message)
            return
        # Top-level message in the channel: routed as an event, which fires
        # the channel triggers that create and map its session.
        channel_id = str(getattr(message.channel, "id", "") or "")
        adapter = entry.adapters_by_channel_id.get(channel_id)
        if adapter is None or getattr(adapter, "_sp", None) is None:
            return
        await _route_channel_event(adapter, provider_id, message)

    # Bind the handlers to the real gateway event names. The base
    # ``discord.Client`` dispatches by looking up ``self.on_<event>`` (this is
    # exactly what ``@client.event`` does via setattr on the coroutine's
    # __name__). Our handlers are named ``_on_interaction``/``_on_message``, so
    # ``client.event`` would store them under the wrong attribute and they'd
    # never fire; ``add_listener`` doesn't exist on the base Client. Assigning
    # the correctly-named attributes directly is the supported registration.
    client.on_interaction = _on_interaction
    client.on_message = _on_message



async def _discord_factory(
    provider: ChannelProvider,
    channel: Channel,
    inbox,
    *,
    storage_provider=None,
    event_bus=None,
    claim_engine=None,
    artifact_registry=None,
    workspace_registry=None,
    scheduler=None,
    owns_inbound=True,
    **_kw,
):
    adapter = DiscordChannelAdapter(
        provider=provider, channel=channel, inbox=inbox,
        storage_provider=storage_provider, event_bus=event_bus,
        claim_engine=claim_engine, artifact_registry=artifact_registry,
        workspace_registry=workspace_registry, scheduler=scheduler,
    )
    adapter.owns_inbound = owns_inbound
    await adapter.initialize()
    conn = DISCORD_CONNECTIONS.entry(provider.id)
    if conn is not None and owns_inbound:  # none on a posting-only connection (W7)
        try:
            _install_handlers(provider.id, conn.client, channel)
        except BaseException:
            await finish_cleanup(retry_cleanup(adapter.aclose, f"channel adapter {channel.id}"))
            raise
    return adapter


register_adapter_factory(ChannelProviderType.DISCORD, _discord_factory)


__all__ = ["_discord_factory"]
