"""Register the Slack adapter factory at import, and the bolt handlers once per shared connection."""

from __future__ import annotations

import logging
from typing import Any

from primer.channel.retirement import ListenerCallbacks, finish_cleanup, retry_cleanup
from primer.channel.adapter import APPROVAL_ROUTED_NOTICE, refusal_notice
from primer.channel.gate_tag import split_gate_suffix
from primer.channel.factory import register_adapter_factory
from primer.channel.slack.adapter import (
    REJECT_MODAL_CALLBACK_ID,
    SlackChannelAdapter,
)
from primer.channel.slack.connection import SLACK_CONNECTIONS
from primer.channel.slack.normalizer import _ROUTED_SUBTYPES
from primer.model.channel import (
    Channel, ChannelProvider, ChannelProviderType,
)


logger = logging.getLogger(__name__)


_HANDLERS_INSTALLED: set[str] = set()
# A closed connection takes its handlers with it, so the next connection of the provider gets them again (W8).
SLACK_CONNECTIONS.on_close = lambda provider_id: _HANDLERS_INSTALLED.discard(provider_id)


async def _route_channel_event(
    adapter: Any, provider_id: str, event: dict, *,
    mentions_bot: bool = False,
) -> bool:
    """Normalize a fresh inbound message event and fire a matching channel-trigger rule.

    ``mentions_bot`` is the caller's, from the message text. ``True`` when a rule was dispatched: the caller must skip
    chat dispatch. Best effort: failures are logged and give ``False``.
    """
    router = adapter._inbound_router()
    if router is None:
        return False
    try:
        from primer.channel.slack.normalizer import SlackEventNormalizer

        payload = dict(event)
        payload["mentions_bot"] = bool(mentions_bot)
        normalizer = SlackEventNormalizer(provider_id=provider_id)
        normalized = await normalizer.normalize(
            {"type": "message", "payload": payload},
        )
        if normalized is None:
            return False
        media_parts = await adapter.collect_inbound_media(event)
        await router.route_event(
            event=normalized, channel=adapter._channel,
            media_parts=media_parts or None,
        )
        return True
    except Exception:  # noqa: BLE001 -- never break chat-surface dispatch
        logger.exception("slack: channel-event routing failed")
        return False


async def _tell_the_approval_is_routed_elsewhere(
    client: Any, channel_id: str | None, user_id: str | None, notice: str = APPROVAL_ROUTED_NOTICE,
) -> None:
    """Tell only the clicker (ephemeral) why their decision was refused; the message stays. Best effort."""
    if not channel_id or not user_id:
        logger.warning("slack: a refused approval could not be reported to the clicker (no channel or user id)")
        return
    try:
        await client.chat_postEphemeral(channel=channel_id, user=user_id, text=notice)
    except Exception:
        logger.exception("slack: chat.postEphemeral for a refused approval failed")


def _install_handlers(provider_id: str, app: Any) -> None:
    """One-shot handler installation per shared connection."""
    if provider_id in _HANDLERS_INSTALLED:
        return
    _HANDLERS_INSTALLED.add(provider_id)
    # Bind SDK callbacks to the entry that installed them, including callbacks
    # the SDK has scheduled but has not yet started when this generation retires.
    entry = SLACK_CONNECTIONS.entry(provider_id)
    callbacks = ListenerCallbacks()
    if entry is not None:
        entry.callbacks = callbacks

    @app.action("approve")
    @callbacks.guard
    async def _on_approve(ack, body, client):
        await ack()
        try:
            verb, ws, sid, tcid = body["actions"][0]["value"].split(":", 3)
            tcid, gate_id = split_gate_suffix(tcid)
        except Exception:
            logger.warning("slack: malformed approve value")
            return
        channel_id = body["channel"]["id"]
        adapter = entry.adapters_by_channel_id.get(channel_id) if entry else None
        if adapter is None:
            return
        user_id = body.get("user", {}).get("id")
        accepted = await adapter._handle_decision(
            workspace_id=ws, session_id=sid, tool_call_id=tcid,
            decision="approved", reason=None,
            user_id=user_id, gate_id=gate_id,
        )
        if not accepted:
            # Refused: the gate is routed to specific approvers, or the click is for an approval since replaced. Say so to the clicker; the
            # message is not "Approved".
            await _tell_the_approval_is_routed_elsewhere(client, channel_id, user_id, refusal_notice(accepted))
            return
        # Replace the buttons with an "Approved by @user" note.
        from primer.channel.slack.render import build_decided_blocks
        msg = body.get("message", {})
        try:
            await client.chat_update(
                channel=channel_id, ts=msg.get("ts"),
                blocks=build_decided_blocks(
                    original_blocks=msg.get("blocks"),
                    decision="approved", slack_user_id=user_id,
                ),
                text="Tool call approved",
            )
        except Exception:
            logger.exception("slack: chat.update after approve failed")

    @app.action("reject")
    @callbacks.guard
    async def _on_reject(ack, body, client):
        await ack()
        try:
            verb, ws, sid, tcid = body["actions"][0]["value"].split(":", 3)
            tcid, gate_id = split_gate_suffix(tcid)
        except Exception:
            return
        from primer.channel.slack.render import build_reject_modal
        # Carry the originating channel + message ts so the modal-submit
        # handler can update the original message after the reason is given.
        view = build_reject_modal(
            workspace_id=ws, session_id=sid, tool_call_id=tcid, gate_id=gate_id,
            channel_id=body.get("channel", {}).get("id"),
            message_ts=body.get("message", {}).get("ts"),
        )
        try:
            await client.views_open(trigger_id=body["trigger_id"], view=view)
        except Exception:
            logger.exception("slack: views.open failed")


    @app.view(REJECT_MODAL_CALLBACK_ID)
    @callbacks.guard
    async def _on_modal_submit(ack, body, view, client):
        await ack()
        # private_metadata: reject:ws:sid:tcid[:channel:ts]
        parts = view.get("private_metadata", "").split(":")
        if len(parts) < 4:
            return
        ws, sid = parts[1], parts[2]
        tcid, gate_id = split_gate_suffix(parts[3])
        channel_id = parts[4] if len(parts) > 4 and parts[4] else None
        message_ts = parts[5] if len(parts) > 5 and parts[5] else None
        reason = (
            view["state"]["values"]["reason"]["reason_text"]["value"] or ""
        ).strip() or None
        user_id = body.get("user", {}).get("id")
        # Modal submissions don't carry the originating channel_id; route the
        # rejection through any adapter under this provider (inbox dedupes).
        if entry is None:
            return
        accepted = None            # None: no adapter under this provider, so nothing was relayed (else True or a falsy DecisionRefused)
        for adapter in entry.adapters_by_channel_id.values():
            accepted = await adapter._handle_decision(
                workspace_id=ws, session_id=sid, tool_call_id=tcid,
                decision="rejected", reason=reason,
                user_id=user_id, gate_id=gate_id,
            )
            break  # first wins; the inbox dedupes anyway
        if accepted is None:
            return                              # nothing was relayed: the message must not say it was rejected
        if not accepted:
            await _tell_the_approval_is_routed_elsewhere(client, channel_id, user_id, refusal_notice(accepted))
            return
        # Replace the buttons on the original message with a "Rejected" note.
        if channel_id and message_ts:
            from primer.channel.slack.render import build_decided_blocks
            orig_blocks = None
            try:
                hist = await client.conversations_history(
                    channel=channel_id, latest=message_ts,
                    oldest=message_ts, inclusive=True, limit=1,
                )
                orig_blocks = (hist.get("messages") or [{}])[0].get("blocks")
                if orig_blocks is None:
                    # A reply in a thread (where approvals are posted) is not in the channel history; conversations.replies
                    # returns it, after the thread's parent (W56d).
                    thread = await client.conversations_replies(
                        channel=channel_id, ts=message_ts, latest=message_ts, oldest=message_ts, inclusive=True,
                    )
                    orig_blocks = next(
                        (m.get("blocks") for m in thread.get("messages") or [] if m.get("ts") == message_ts), None,
                    )
            except Exception:
                logger.warning("slack: history lookup for reject update failed")
            try:
                await client.chat_update(
                    channel=channel_id, ts=message_ts,
                    blocks=build_decided_blocks(
                        original_blocks=orig_blocks, decision="rejected",
                        slack_user_id=user_id, reason=reason,
                    ),
                    text="Tool call rejected",
                )
            except Exception:
                logger.exception("slack: chat.update after reject failed")


    @app.event("message")
    @callbacks.guard
    async def _on_message(event, client, context):
        # Drop bot messages and other subtypes (edits, deletes, joins); file_share and thread_broadcast are real messages.
        subtype = event.get("subtype")
        if event.get("bot_id") or (subtype and subtype not in _ROUTED_SUBTYPES):
            return
        thread_ts = event.get("thread_ts")
        channel_id = event["channel"]
        adapter = entry.adapters_by_channel_id.get(channel_id) if entry else None
        if adapter is None:
            return
        # A row with an open gate takes the reply as its answer; a row without one is only the thread's session mapping, and
        # the router below steers it.
        if thread_ts is not None:
            sp = getattr(adapter, "_sp", None)
            if sp is not None:
                from primer.channel.correlation import CorrelationStore
                try:
                    rec = await CorrelationStore(sp).lookup(
                        adapter._channel.id, thread_ts,
                    )
                except Exception:
                    rec = None
                if rec is not None and rec.kind == "session" and rec.tool_call_id:
                    relayed = await adapter._handle_text_reply(
                        workspace_id=rec.workspace_id, session_id=rec.session_id,
                        tool_call_id=rec.tool_call_id,
                        text=event.get("text", ""),
                        user_id=event.get("user"),
                        gate_id=getattr(rec, "gate_id", None),
                    )
                    if not relayed:
                        # The question was replaced since this thread's prompt: the reply answered nothing. Tell the person (best effort).
                        await _tell_the_approval_is_routed_elsewhere(client, channel_id, event.get("user"), refusal_notice(relayed))
                        if getattr(relayed, "keep_open", False):
                            # The reply was not an answer (a choices question): the question is still
                            # open, so its gate stays and the next reply reaches it.
                            return
                    # One reply answers one question (or finds it replaced): only the gate is cleared, so the thread
                    # stays mapped to its session and the next reply steers it. Only THAT gate: a newer question asked
                    # since is left open.
                    try:
                        await CorrelationStore(sp).clear_gate(
                            adapter._channel.id, thread_ts, rec.tool_call_id,
                        )
                    except Exception:
                        logger.warning("slack: clearing the answered question of thread %s failed", thread_ts, exc_info=True)
                    return
        # Every inbound message is a routed event: the thread IS the session, with no chat fallback.
        if getattr(adapter, "_sp", None) is None:
            return
        # The bot id comes from the bolt context, else the adapter's auth.test; unknown is False. Only the message event is
        # routed, not app_mention (Slack sends both), so one mention routes once.
        bot_user_id = getattr(context, "bot_user_id", None)
        if not bot_user_id:
            bot_user_id = await adapter.bot_user_id()
        mentions_bot = bool(
            bot_user_id and f"<@{bot_user_id}>" in (event.get("text") or ""),
        )
        await _route_channel_event(
            adapter, provider_id, event, mentions_bot=mentions_bot,
        )


async def _slack_factory(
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
    adapter = SlackChannelAdapter(
        provider=provider, channel=channel, inbox=inbox,
        storage_provider=storage_provider, event_bus=event_bus,
        claim_engine=claim_engine, artifact_registry=artifact_registry,
        workspace_registry=workspace_registry, scheduler=scheduler,
    )
    adapter.owns_inbound = owns_inbound
    await adapter.initialize()
    # The connection is now acquired; install handlers on it once (none on a posting-only connection, W7).
    conn = SLACK_CONNECTIONS.entry(provider.id)
    if conn is not None and owns_inbound:
        try:
            _install_handlers(provider.id, conn.conn.app)
        except BaseException:
            await finish_cleanup(retry_cleanup(adapter.aclose, f"channel adapter {channel.id}"))
            raise
    return adapter


register_adapter_factory(ChannelProviderType.SLACK, _slack_factory)


__all__ = ["_slack_factory"]
