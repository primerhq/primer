"""Route a normalized inbound ChannelEvent: a known thread first, else the channel triggers.

A thread with a ChannelCorrelation is a reply: it answers the open gate, or is the session's next message, and NEVER
fans out to triggers. Otherwise every matching ``kind="channel"`` trigger fires with the event in
``extra_context["event"]``, failures isolated.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace

from primer.channel.correlation import CorrelationStore
from primer.channel.reply_binding import SESSION_REPLY_BINDING_KEY
from primer.int.storage_provider import StorageProvider
from primer.model.channel import Channel
from primer.model.channel_event import ChannelEvent
from primer.model.envelope import RELAY_EVERY_TURN_KEY
from primer.model.event_matcher import channel_event_text_budget
from primer.model.storage import Op, OffsetPage
from primer.model.trigger import Trigger
from primer.model.workspace_session import SessionStatus, WorkspaceSession
from primer.session.steer_delivery import DELIVERED_MISSING, deliver_steer
from primer.storage.q import Q
from primer.trigger.dispatch import enabled_subscriptions, owner_keys
from primer.trigger.dispatch import fire_trigger as _default_fire_trigger
from primer.trigger.subscribers import DispatchDeps


logger = logging.getLogger(__name__)


def mapping_anchor(event: ChannelEvent) -> str | None:
    """The correlation key of the event's conversation: the thread, else the sender for a DM, else None (fires fresh)."""
    if event.thread_anchor:
        return event.thread_anchor
    if event.surface == "dm" and event.sender is not None:
        return f"dm:{event.sender.external_id}"
    return None


@dataclass
class ChannelRouteOutcome:
    """What routing did: ``kind`` is "gate", "steer", "fired" or "ignored"."""

    kind: str
    session_id: str | None = None
    fire_ids: list[str] = field(default_factory=list)


#: Events this process already routed, oldest first, to first-seen time. Platforms redeliver an event they think was
#: missed; routing it again would start a second session or steer twice.
_SEEN_EVENTS: OrderedDict[tuple, float] = OrderedDict()
_SEEN_EVENTS_MAX = 10_000
_SEEN_EVENTS_TTL_SECONDS = 600.0


def _first_delivery(key: tuple) -> bool:
    """Record ``key`` and answer whether this is its first delivery inside the TTL. The set stays bounded."""
    now = time.monotonic()
    while _SEEN_EVENTS:
        oldest, seen_at = next(iter(_SEEN_EVENTS.items()))
        if now - seen_at < _SEEN_EVENTS_TTL_SECONDS and len(_SEEN_EVENTS) < _SEEN_EVENTS_MAX:
            break
        del _SEEN_EVENTS[oldest]
    if key in _SEEN_EVENTS:
        return False
    _SEEN_EVENTS[key] = now
    return True


#: ``(channel_id, anchor)`` -> ``[lock, users]``: a conversation routes one event at a time, in order, so a second
#: quick message finds the session the first started. An entry lives only while routing.
_CONVERSATION_LOCKS: dict[tuple[str, str], list] = {}

#: Across processes the get-or-create of a conversation's session is a conditional insert (``CorrelationStore.claim_thread``).
#: A message that loses it waits up to this long for the winner's session, looking this often, then starts one itself.
_CLAIM_WAIT_SECONDS = 30.0
_CLAIM_POLL_SECONDS = 0.2


@contextlib.asynccontextmanager
async def _conversation_lock(key, locks: dict = _CONVERSATION_LOCKS):
    """Hold ``key``'s lock in ``locks`` (default: the conversations being routed); entries live only while in use."""
    entry = locks.setdefault(key, [asyncio.Lock(), 0])
    entry[1] += 1
    try:
        async with entry[0]:
            yield
    finally:
        entry[1] -= 1
        if not entry[1]:
            del locks[key]


def _artefacts(result) -> list[tuple[str, str | None]]:
    """``(session id, subscription id)`` of every session a fire started or fed, in the order the subscriptions ran."""
    return [
        (envelope["artefact_id"], envelope.get("subscription_id"))
        for envelope in result.results
        if envelope.get("ok") and not envelope.get("skipped") and envelope.get("artefact_id")
    ]


#: Binding kinds that START a session; a room with ``chats.enabled`` false does not fire them.
SESSION_STARTING_KINDS: frozenset[str] = frozenset({"agent_fresh_session", "graph_fresh_session"})


#: Rooms whose session-starting bindings were dropped by :func:`_without_session_starts` and reported: the warning fires
#: once per room and process, not once per event.
_ROOM_DISABLED_REPORTED: set[str] = set()


def _without_session_starts(triggers: list, subscriptions: dict, *, event: ChannelEvent, channel_id: str | None) -> tuple[list, dict]:
    """Drop the bindings that would start a session in a room whose ``chats.enabled`` is false.

    A trigger left with none by the drop is not fired (it would record a fire that did nothing). Counted once per event.
    """
    from primer.observability import metrics

    kept_triggers: list = []
    kept: dict = {}
    dropped = 0
    dropped_triggers: list[str] = []
    for trigger in triggers:
        subs = subscriptions.get(trigger.id, [])
        remaining = [sub for sub in subs if sub.config.kind not in SESSION_STARTING_KINDS]
        gone = len(subs) - len(remaining)
        if gone:
            dropped_triggers.append(trigger.id)
        dropped += gone
        kept[trigger.id] = remaining
        if remaining or not subs:
            kept_triggers.append(trigger)
    if dropped:
        metrics.channel_events_skipped_total.labels(reason="room_disabled").inc()
        # Once per room and process: the steady-state drop is expected, but the FIRST one must say the room and its
        # triggers, so an operator who sees no session start can find the switch that stopped it.
        room_key = channel_id or (event.room_external_id or "?")
        if room_key not in _ROOM_DISABLED_REPORTED:
            _ROOM_DISABLED_REPORTED.add(room_key)
            logger.warning(
                "channel event %s: room %s has chats.enabled false; %d binding(s) that start a session were not fired (triggers %s); "
                "the room will not start sessions until the channel is re-enabled",
                event.event_id, room_key, dropped, ", ".join(dropped_triggers),
            )
    return kept_triggers, kept


#: Subscriptions whose stored ``dm_sender`` has been reported, so the warning is logged once per subscription and process.
_DM_SENDER_REPORTED: set[str] = set()


def outbound_binding(
    reply_target,
    *,
    channel_id: str,
    thread_anchor: str | None,
    interactive: bool,
    maps_conversation: bool,
    subscription_id: str | None = None,
) -> dict | None:
    """The reply binding (metadata form) for a session a binding starts or feeds, or None for none.

    Per ``reply_target`` (docs/dev/subsystems/channels.md); with none, only the session that maps the conversation gets
    one. ``quiet`` (not ``interactive``) posts no turn answers, only questions, approval requests and updates.
    """
    quiet = not interactive
    if reply_target is None:
        if not maps_conversation:
            return None
        return {"channel_id": channel_id, "anchor": thread_anchor, "quiet": quiet}
    if reply_target == "dm_sender":
        if subscription_id not in _DM_SENDER_REPORTED:
            _DM_SENDER_REPORTED.add(subscription_id)
            logger.warning(
                "channel binding %s has reply_target 'dm_sender', which no channel can post to; its sessions answer in the "
                "source thread or room instead. Change the binding's reply_target.", subscription_id,
            )
        reply_target = "source_thread"
    if reply_target == "source_thread":
        return {"channel_id": channel_id, "anchor": thread_anchor, "quiet": quiet}
    if reply_target == "source_room":
        return {"channel_id": channel_id, "anchor": None, "quiet": quiet}
    if reply_target == "none":
        return {"channel_id": channel_id, "anchor": thread_anchor, "quiet": True, "silent": True}
    return {
        "channel_id": reply_target.channel_id,
        "anchor": reply_target.anchor,
        "quiet": quiet or bool(reply_target.quiet),
        # The target's anchor is a SHARED one: every session of this binding posts into the same thread, so an ask_user
        # question opens the session's own thread and the anchor carries no thread-to-session row.
        "shared_anchor": True,
    }


def _posts_answers(binding: dict | None) -> bool:
    """Whether a session with this binding has the answer of each turn posted: somebody in the chat reads it."""
    return binding is not None and not binding["quiet"]


class ChannelEventRouter:
    """Route a normalized ``ChannelEvent`` correlation-first, else fire rules."""

    def __init__(
        self,
        *,
        storage_provider: StorageProvider,
        correlation_store: CorrelationStore,
        fire_deps: DispatchDeps,
        event_bus=None,
        fire_trigger=_default_fire_trigger,
        artifact_registry=None,
        stt_registry=None,
    ) -> None:
        self._sp = storage_provider
        self._correlation = correlation_store
        self._fire_deps = fire_deps
        self._bus = event_bus
        self._fire_trigger = fire_trigger
        self._artifacts = artifact_registry
        self._stt_registry = stt_registry

    async def route_event(
        self,
        *,
        event: ChannelEvent,
        channel: Channel | None,
        media_parts: list | None = None,
    ) -> ChannelRouteOutcome:
        """Route one inbound event; a redelivery this process already routed is ignored."""
        key = (event.provider_id, event.room_external_id, getattr(event.type, "value", event.type), event.event_id)
        if event.event_id and not _first_delivery(key):
            logger.info("channel event %s in %s was delivered again; already routed", event.event_id, event.room_external_id)
            return ChannelRouteOutcome(kind="ignored")
        try:
            channel_id = event.channel_id or (channel.id if channel is not None else None)
            anchor = mapping_anchor(event)
            if anchor is None or channel_id is None:
                return await self._route(event=event, channel=channel, media_parts=media_parts)
            async with _conversation_lock((channel_id, anchor)):
                return await self._route(event=event, channel=channel, media_parts=media_parts)
        except BaseException:
            _SEEN_EVENTS.pop(key, None)  # routing failed: a redelivery may try again
            raise

    async def _route(
        self,
        *,
        event: ChannelEvent,
        channel: Channel | None,
        media_parts: list | None,
        claim: bool = True,
    ) -> ChannelRouteOutcome:
        channel_id = event.channel_id or (channel.id if channel is not None else None)

        # Normalizers set only ``room_external_id``; stamp the internal channel id, or the session gets no reply route.
        if channel is not None and not event.channel_id:
            event.channel_id = channel.id

        # ----- (1) Correlation-first -----------------------------------
        anchor = mapping_anchor(event)
        record = None
        if anchor and channel_id is not None:
            record = await self._correlation.lookup(channel_id, anchor)
            if record is not None and record.session_id is None:
                # A claim: another process is starting this conversation's session. Wait for it, then route again.
                if claim:
                    await self._await_claim(channel_id, anchor)
                    return await self._route(event=event, channel=channel, media_parts=media_parts, claim=False)
                record = None  # the claimer never finished: start the conversation here
            if record is not None and record.kind == "session" and record.tool_call_id:
                # The session may have ENDED before the reply arrived: publishing on its dead resume key drops the reply, and could
                # re-arm an ENDED row. Reopen and steer it instead, like any plain message.
                sessions = self._sp.get_storage(WorkspaceSession)
                target = await sessions.get(record.session_id)
                if target is not None and target.status == SessionStatus.ENDED:
                    await self._correlation.clear_gate(channel_id, anchor, record.tool_call_id)
                    delivery = await deliver_steer(
                        session_id=record.session_id,
                        text=await self._steer_text(
                            event=event,
                            media_parts=media_parts,
                            workspace_ids=[target.workspace_id],
                            fire_id=event.event_id,
                        ),
                        parallelism="queue",
                        # A reply from a chat is a person on the other end.
                        human_intent=True,
                        storage_provider=self._sp,
                        scheduler=self._fire_deps.scheduler,
                        claim_engine=self._fire_deps.claim_engine,
                        workspace_registry=self._fire_deps.workspace_registry,
                        event_bus=self._bus,
                        # Channel senders are not primer users: the turn runs as the session's creator.
                        by=target.initiated_by,
                        # A channel's own answer routing (above) is the only thing that resolves an ask_user park;
                        # this steer must never be taken as that answer too.
                        may_answer_ask_user=False,
                    )
                    if delivery.outcome != DELIVERED_MISSING:
                        return ChannelRouteOutcome(
                            kind="steer", session_id=record.session_id,
                        )
                    logger.info(
                        "channel event: gate target %s/%s ended and could "
                        "not be reopened; treating as a new thread",
                        channel_id, anchor,
                    )
                else:
                    if self._bus is None:
                        logger.warning(
                            "channel event: session correlation for %s but "
                            "no event bus; dropping reply", channel_id,
                        )
                        return ChannelRouteOutcome(kind="ignored")
                    # Through the inbox: it resolves the key the gate waits on from the row (a graph node's key holds the node id) and
                    # applies the stale-gate fence.
                    from primer.channel.inbox import ChannelInbox
                    from primer.model.ask_choices import ChoicesAnswerRefusedError
                    from primer.model.envelope import ResponseEnvelope
                    from primer.session.gate_token import StaleGateError

                    try:
                        await ChannelInbox(event_bus=self._bus, storage_provider=self._sp).handle_response(ResponseEnvelope(
                            kind="ask_user", workspace_id=record.workspace_id, session_id=record.session_id,
                            tool_call_id=record.tool_call_id, response=event.text, decision=None, reason=None,
                            gate_id=getattr(record, "gate_id", None),
                        ))
                    except ChoicesAnswerRefusedError as refused:
                        # Not an answer to the choices question: the gate stays open.
                        # shortcut: this router has no platform handle, so no notice is sent (the adapters' reply paths do); logged.
                        logger.warning(
                            "channel event: reply for %s/%s is not an answer to the choices question (%s); keeping it open",
                            channel_id, anchor, refused.notice,
                        )
                        return ChannelRouteOutcome(kind="ignored", session_id=record.session_id)
                    except StaleGateError:
                        # The thread's prompt was replaced by a newer question: this text is not its answer. The stale gate is cleared and the text
                        # falls through to the steer below, like a reply in a thread with no open gate.
                        logger.info(
                            "channel event: reply for %s/%s names a prompt that has been replaced; steering instead", channel_id, anchor,
                        )
                        await self._correlation.clear_gate(channel_id, anchor, record.tool_call_id)
                    else:
                        # One reply answers one gate: clear it, so the next reply steers the session.
                        await self._correlation.clear_gate(channel_id, anchor, record.tool_call_id)
                        return ChannelRouteOutcome(
                            kind="gate", session_id=record.session_id,
                        )
            if record is not None and record.kind == "session":
                # No open gate: the reply is the session's next user message (one landing mid-turn is taken at the drain checkpoint).
                # Channel senders are not primer users: the turn runs as the session's creator.
                target = await self._sp.get_storage(WorkspaceSession).get(record.session_id)
                delivery = await deliver_steer(
                    session_id=record.session_id,
                    text=await self._steer_text(
                        event=event,
                        media_parts=media_parts,
                        workspace_ids=[record.workspace_id],
                        fire_id=event.event_id,
                    ),
                    parallelism="queue",
                    # A thread reply is a human conversation.
                    human_intent=True,
                    storage_provider=self._sp,
                    scheduler=self._fire_deps.scheduler,
                    claim_engine=self._fire_deps.claim_engine,
                    workspace_registry=self._fire_deps.workspace_registry,
                    event_bus=self._bus,
                    by=target.initiated_by if target is not None else None,
                    # Only the routing above resolves an ask_user park: this steer must not be taken as that answer, even while the
                    # session is still parked on an earlier question.
                    may_answer_ask_user=False,
                )
                if delivery.outcome != DELIVERED_MISSING:
                    return ChannelRouteOutcome(
                        kind="steer", session_id=record.session_id,
                    )
                # The session was deleted but the thread lives on: fall
                # through so the fresh-thread path re-maps it.
                logger.info(
                    "channel event: mapping for %s/%s points at a deleted "
                    "session; treating as a new thread",
                    channel_id, anchor,
                )

        # ----- (2) Fresh event -> fire channel triggers ----------------
        triggers = await self._resolve_channel_triggers(
            event.provider_id, channel_id,
        )
        event_payload = event.model_dump(mode="json")
        extra_context = {"event": event_payload}
        # All triggers of one event share ONE text_pattern match budget, split between the subscriptions' owners, so N triggers
        # cannot multiply it. The subscriptions are read once here and handed to fire_trigger through the budget.
        subscriptions = {trigger.id: await enabled_subscriptions(self._sp, trigger.id) for trigger in triggers}
        if not await self._room_starts_sessions(channel_id, channel):
            triggers, subscriptions = _without_session_starts(triggers, subscriptions, event=event, channel_id=channel_id)
        claimed = False
        if claim and record is None and anchor is not None and channel_id is not None and triggers:
            # The get-or-create of the conversation's session is a conditional insert, not this method's lookup: losing
            # it means another process is starting the session, so wait for it and steer into it.
            if not await self._correlation.claim_thread(channel_id=channel_id, anchor=anchor):
                await self._await_claim(channel_id, anchor)
                return await self._route(event=event, channel=channel, media_parts=media_parts, claim=False)
            claimed = True
        if media_parts:
            # The created session's FIRST instruction references the same landed files the steer path composes: the
            # attachments land under media/<event id>/ in every workspace a binding about to fire starts a session in.
            event_payload["text"] = await self._steer_text(
                event=event,
                media_parts=media_parts,
                workspace_ids=[getattr(sub.config, "workspace_id", None) for subs in subscriptions.values() for sub in subs],
                fire_id=event.event_id,
            )
        try:
            return await self._fire_and_map(
                event=event, triggers=triggers, subscriptions=subscriptions, extra_context=extra_context,
                channel_id=channel_id, anchor=anchor,
            )
        finally:
            if claimed:
                await self._correlation.release_claim(channel_id=channel_id, anchor=anchor)

    async def _await_claim(self, channel_id: str, anchor: str) -> None:
        """Wait until another process's claim on a conversation names its session or is gone, at most the claim wait."""
        deadline = time.monotonic() + _CLAIM_WAIT_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(_CLAIM_POLL_SECONDS)
            record = await self._correlation.lookup(channel_id, anchor)
            if record is None or record.session_id is not None:
                return
        logger.warning(
            "channel event: conversation %s/%s was claimed but no session appeared in %.0fs; starting one here",
            channel_id, anchor, _CLAIM_WAIT_SECONDS,
        )

    async def _fire_and_map(
        self,
        *,
        event: ChannelEvent,
        triggers: list,
        subscriptions: dict,
        extra_context: dict,
        channel_id: str | None,
        anchor: str | None,
    ) -> ChannelRouteOutcome:
        """Fire the matched triggers and map the conversation to the first session they start or feed."""
        fire_ids: list[str] = []
        mapped_session_id: str | None = None
        asked = False

        def binding_of(sub, *, maps_conversation: bool) -> dict | None:
            return outbound_binding(
                getattr(sub, "reply_target", None),
                channel_id=channel_id,
                thread_anchor=event.thread_anchor,
                interactive=interactive,
                maps_conversation=maps_conversation,
                subscription_id=getattr(sub, "id", None),
            )

        def posts_answers(sub) -> bool:
            """Whether the answers of the session ``sub`` is about to start are posted; the first one asked about has the conversation."""
            nonlocal asked
            first = not asked and mapped_session_id is None and anchor is not None
            asked = True
            return _posts_answers(binding_of(sub, maps_conversation=first))

        fire_deps = self._fire_deps if channel_id is None else replace(self._fire_deps, posts_answers=posts_answers)
        keys = await owner_keys(self._sp, [sub for subs in subscriptions.values() for sub in subs])
        with channel_event_text_budget(owner_keys=keys, subscriptions=subscriptions):
            for trigger in triggers:
                interactive = bool(getattr(trigger.config, "interactive", True))
                try:
                    result = await self._fire_trigger(
                        trigger_id=trigger.id,
                        scheduled_for=None,
                        deps=fire_deps,
                        extra_context=extra_context,
                    )
                except Exception:  # noqa: BLE001 -- isolate per-trigger failures
                    logger.exception(
                        "channel event: fire_trigger raised for %s", trigger.id,
                    )
                    continue
                fire_id = getattr(result, "fire_id", None)
                if fire_id is not None:
                    fire_ids.append(fire_id)
                if channel_id is None:
                    continue
                by_id = {sub.id: sub for sub in subscriptions.get(trigger.id, [])}
                for created, sub_id in _artefacts(result):
                    # A conversation maps to exactly ONE session: only the first one a fire starts or feeds binds the thread.
                    maps_conversation = mapped_session_id is None and anchor is not None
                    binding = binding_of(by_id.get(sub_id), maps_conversation=maps_conversation)
                    if not maps_conversation and binding is None:
                        continue
                    await self._map_thread(
                        channel_id=channel_id,
                        anchor=anchor if maps_conversation else None,
                        binding=binding,
                        session_id=created,
                    )
                    if maps_conversation:
                        mapped_session_id = created
        if fire_ids:
            return ChannelRouteOutcome(
                kind="fired",
                session_id=mapped_session_id,
                fire_ids=fire_ids,
            )
        return ChannelRouteOutcome(kind="ignored")

    async def _map_thread(
        self,
        *,
        channel_id: str,
        anchor: str | None,
        binding: dict | None,
        session_id: str,
    ) -> None:
        """Bind the conversation (``anchor`` -> session) and the session's replies (``binding``).

        ``anchor`` is the mapping key and may be a synthetic ``dm:<sender>``; the binding's anchor is the real thread id (None
        in a DM), so the outbound side never resolves a synthetic key as a thread.
        """
        from primer.model.workspace_session import WorkspaceSession

        sessions = self._sp.get_storage(WorkspaceSession)
        row = await sessions.get(session_id)
        if row is None:
            return
        if anchor is not None:
            await self._correlation.upsert_thread_session(
                channel_id=channel_id,
                anchor=anchor,
                workspace_id=row.workspace_id,
                session_id=session_id,
            )
        if binding is None:
            return
        # Two metadata leaves, never the whole row read above: the session is live (a fresh one is being claimed, a fed one may be
        # in a turn), and a whole-document write from that read would undo what its worker wrote since.
        leaves = {("metadata", SESSION_REPLY_BINDING_KEY): binding}
        if _posts_answers(binding):
            leaves[("metadata", RELAY_EVERY_TURN_KEY)] = True
        await sessions.patch_if(session_id, None, set_paths=leaves, where={"workspace_id": [row.workspace_id]})

    async def _room_starts_sessions(self, channel_id: str | None, channel: Channel | None) -> bool:
        """Whether a message here may start a session (``chats.enabled``), read from the stored row: the adapter's copy can be
        stale. An unknown room starts sessions.
        """
        row = None
        if channel_id is not None:
            try:
                row = await self._sp.get_storage(Channel).get(channel_id)
            except Exception:  # noqa: BLE001 - fall back to the adapter's copy rather than fail the route
                logger.warning("channel event: channel %s could not be read; using the adapter's copy", channel_id, exc_info=True)
        row = row if row is not None else channel
        if row is None:
            return True
        chats = getattr(getattr(row, "config", None), "chats", None)
        return bool(getattr(chats, "enabled", False))

    async def _steer_text(
        self,
        *,
        event: ChannelEvent,
        media_parts: list | None,
        workspace_ids: list[str | None],
        fire_id: str,
    ) -> str:
        """Land any attachments in each named workspace, then build the text the session receives."""
        from primer.channel.media_in import (
            compose_steer_text,
            land_media_in_workspace,
            resolve_active_stt,
            transcribe_voice_parts,
        )

        if not media_parts:
            return event.text or ""
        registry = self._fire_deps.workspace_registry
        store = await self._artifact_store()
        paths: list[str] = []
        for workspace_id in dict.fromkeys(w for w in workspace_ids if w):
            workspace = None
            if registry is not None:
                try:
                    workspace = await registry.get_workspace(workspace_id)
                except Exception:  # noqa: BLE001 - land nothing rather than fail
                    logger.warning(
                        "channel media: workspace %s unreachable", workspace_id,
                        exc_info=True,
                    )
            if workspace is not None:
                landed = await land_media_in_workspace(
                    workspace=workspace,
                    fire_id=fire_id,
                    parts=media_parts,
                    artifact_storage=store,
                )
                paths = paths or landed  # every workspace gets the same media/<fire_id>/ paths
        stt = await resolve_active_stt(self._sp, self._stt_registry)
        transcript, note = await transcribe_voice_parts(
            parts=media_parts, artifact_storage=store, stt=stt,
        )
        return compose_steer_text(
            event.text, paths, transcript=transcript, note=note,
        )

    async def _artifact_store(self):
        """The ArtifactStorage behind the injected registry, or None; a registry passed as a store resolves no part."""
        if self._artifacts is None:
            return None
        try:
            return await self._artifacts.get_default()
        except Exception:  # noqa: BLE001 - no store means inline bytes only
            logger.warning(
                "channel media: artifact store unavailable", exc_info=True,
            )
            return None

    async def _resolve_channel_triggers(
        self, provider_id: str, channel_id: str | None,
    ) -> list[Trigger]:
        """Page ``kind="channel"`` triggers for *provider_id*, keeping those
        whose ``channel_id`` is unset (provider-wide) or equal to *channel_id*."""
        storage = self._sp.get_storage(Trigger)
        # The provider is filtered in the query: decoding every channel trigger of every provider per inbound message
        # was the cost.
        q = Q(Trigger).where_op("config.kind", Op.EQ, "channel").where_op("config.provider_id", Op.EQ, provider_id)
        matched: list[Trigger] = []
        offset = 0
        while offset < 10_000:
            page = await storage.find(
                q.build(), OffsetPage(offset=offset, length=200, want_total=False),
            )
            for trigger in page.items:
                cfg_channel = getattr(trigger.config, "channel_id", None)
                if cfg_channel is None or cfg_channel == channel_id:
                    matched.append(trigger)
            if len(page.items) < 200:
                break
            offset += 200
        return matched


__all__ = ["ChannelEventRouter", "ChannelRouteOutcome", "mapping_anchor"]
