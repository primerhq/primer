"""Channel adapter ABC + provider-agnostic envelope types."""

from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from collections import OrderedDict
from typing import Any

from primer.model.channel import ChannelProviderType
# Envelopes live in core model so agent and worker code never imports primer.channel; re-exported for adapters and tests.
from primer.model.envelope import PromptEnvelope, ResponseEnvelope

logger = logging.getLogger(__name__)

# Channels that anchor one thread per chat (multi-type). Telegram has no
# threads (single-type: one 1:1 chat per channel).
_THREADED_PROVIDERS = frozenset({
    ChannelProviderType.SLACK, ChannelProviderType.DISCORD,
})

# Cap for each adapter's correlation maps, so a long-lived bot does not grow without limit. An evicted open park falls
# back to the CorrelationStore or to the ids in the button payload.
DEFAULT_CACHE_MAXSIZE = 10_000


class BoundedDict(OrderedDict):
    """An insertion-ordered dict that evicts the oldest entry past ``maxsize``; re-inserting a key refreshes it."""

    def __init__(self, *, maxsize: int = DEFAULT_CACHE_MAXSIZE) -> None:
        super().__init__()
        self._maxsize = maxsize

    def __setitem__(self, key, value) -> None:
        if key in self:
            self.move_to_end(key)
        super().__setitem__(key, value)
        while len(self) > self._maxsize:
            self.popitem(last=False)


def provider_supports_threads(provider_type: ChannelProviderType) -> bool:
    """True for multi-type channels (Slack/Discord), False for Telegram."""
    return provider_type in _THREADED_PROVIDERS


def session_thread_label(session_id: str) -> str:
    """Title of the session's conversation thread (Slack, Discord)."""
    return f"Agent session {session_id}"


def format_tool_args(tool_args: dict[str, Any] | None) -> str:
    """Tool-call arguments as pretty JSON for a code block; ``str`` when they are not JSON-serialisable."""
    if not tool_args:
        return "{}"
    try:
        return json.dumps(tool_args, indent=2, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(tool_args)


def utf16_fit(text: str, limit: int) -> int:
    """How many leading characters of ``text`` fit in ``limit`` UTF-16 code units (a character outside the BMP is two)."""
    units = 0
    for i, ch in enumerate(text):
        units += 2 if ch > "\uffff" else 1
        if units > limit:
            return i
    return len(text)


def split_text(text: str, limit: int, *, utf16: bool = False) -> list[str]:
    """``text`` as consecutive posts of at most ``limit`` characters (UTF-16 units with ``utf16``, Telegram's measure).

    A post is cut after the last newline, else space, that fits (the separator is dropped), else at the limit.
    """
    parts: list[str] = []
    while (fit := utf16_fit(text, limit) if utf16 else min(limit, len(text))) < len(text):
        cut = text.rfind("\n", 1, fit + 1)
        if cut < 0:
            cut = text.rfind(" ", 1, fit + 1)
        if cut < 0:
            parts.append(text[:fit])
            text = text[fit:]
        else:
            parts.append(text[:cut])
            text = text[cut + 1:]
    parts.append(text)
    return parts


def attribution_header(env: "PromptEnvelope") -> str:
    """One-line attribution prefix for gate posts; empty without a workspace name or a session label."""
    if not (env.workspace_name or env.session_label):
        return ""
    ws = env.workspace_name or "workspace"
    sess = env.session_label or "session"
    return f"\U0001F6E0 Workspace: {ws} · Session: {sess}\n"


#: Told to a chat user whose decision was refused because the gate is routed to specific approvers. Under 200
#: characters: Telegram's alert on a callback query takes no more.
APPROVAL_ROUTED_NOTICE = (
    "This approval is routed to specific approvers, so it cannot be decided from a chat. "
    "Decide it in the console, as one of its approvers or an admin."
)

#: What a chat user is told when their click named an approval that has since been replaced by a newer one under the same tool call id
#: (``ChannelInbox`` raises ``StaleGateError``, C-033). Nothing was decided. Under 200 characters, like the notice above.
APPROVAL_STALE_NOTICE = "This approval was replaced by a newer one, so nothing was decided. Use the newest approval request in this chat."

#: Told when a Telegram button no longer resolves (its tag cache lost the entry): nothing was decided. Under 200 characters.
BUTTON_EXPIRED_NOTICE = "This button has expired; decide it in the console."

#: The same for a reply to an ask_user question that has since been replaced under the same tool call id.
QUESTION_STALE_NOTICE = "This question was replaced by a newer one, so your reply was not sent. Reply to the newest question in this chat."


def ask_choices_listing(env: "PromptEnvelope") -> list[str]:
    """The numbered lines of a choices question, drawn under the prompt; the inbox keeps a non-answer reply open."""
    lines: list[str] = []
    for i, choice in enumerate(env.ask_choices or (), 1):
        line = f"{i}. {choice.get('label')}"
        if choice.get("description"):
            line += f" - {choice['description']}"
        lines.append(line)
    if env.ask_allow_other:
        lines.append("Or reply with your own answer.")
    return lines


class DecisionRefused:
    """A decision that was NOT accepted: falsy, with ``notice`` for the clicker.

    ``keep_open``: the question is still pending, so the caller must NOT clear the reply's correlation.
    """

    __slots__ = ("notice", "keep_open")

    def __init__(self, notice: str, keep_open: bool = False) -> None:
        self.notice = notice
        self.keep_open = keep_open

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return f"DecisionRefused({self.notice!r})"


def refusal_notice(accepted: Any) -> str:
    """The words for a decision that was not accepted: its own notice, else the routed-to-approvers one."""
    return getattr(accepted, "notice", None) or APPROVAL_ROUTED_NOTICE


class ChannelAdapter(ABC):
    """Per-channel adapter instance.

    Subclasses set ``_channel``, ``_inbox`` and the chat-surface wiring in ``__init__``; the shared helpers read them.
    """

    # -- attributes the shared helpers below read off the subclass instance --
    _channel: Any
    _inbox: Any
    _sp: Any
    _bus: Any
    _claim_engine: Any
    # The inbound path creates and steers sessions; None defaults so an adapter without this wiring still builds.
    _workspace_registry: Any = None
    _scheduler: Any = None
    #: The app's speech-to-text registry (``app.state.stt_registry``), set by the channel registry when it builds the
    #: adapter, so a voice message is transcribed through the cached adapter rather than a throwaway one (W56g).
    stt_registry: Any = None
    #: False in a process that does not own inbound (a worker-only one, W7): ``initialize()`` takes a connection for
    #: posting only, with no poller, gateway or socket. The factory sets it before ``initialize()``.
    owns_inbound: bool = True

    @abstractmethod
    async def initialize(self) -> None: ...

    @abstractmethod
    async def aclose(self) -> None: ...

    @abstractmethod
    async def verify(self) -> None:
        """Smoke-test the credential set + target id. Raises on failure."""

    @abstractmethod
    async def post_prompt(
        self, envelope: PromptEnvelope,
    ) -> dict[str, Any]:
        """Render and post the envelope."""

    # -- per-provider hooks ------------------------------------------------

    def _user_id_key(self) -> str:
        """Metadata key for the acting user's id on a :class:`ResponseEnvelope`; each provider overrides it."""
        return "user_id"

    def _user_id_default(self) -> Any:
        """Value stored under :meth:`_user_id_key` when the user id is unknown (Slack ids are strings, the others ints)."""
        return 0

    # -- shared gate-decision relay ----------------------------------------

    async def _handle_decision(
        self, *,
        workspace_id: str, session_id: str, tool_call_id: str,
        decision: str, reason: str | None,
        user_id: Any = None,
        gate_id: str | None = None,
    ) -> "bool | DecisionRefused":
        """Relay an Approve/Reject click to the inbox.

        ``gate_id`` is the id (or first 12 characters) of the gate the button was drawn for. Returns ``True`` when accepted,
        else a falsy :class:`DecisionRefused` (routed to specific approvers, or since replaced): tell the clicker and do not
        mark the message decided. Any other failure raises.
        """
        from primer.session.approvers import ApproverRefusedError
        from primer.session.gate_token import StaleGateError

        try:
            await self._inbox.handle_response(ResponseEnvelope(
                kind="tool_approval",
                workspace_id=workspace_id, session_id=session_id,
                tool_call_id=tool_call_id,
                response=None, decision=decision, reason=reason,
                platform_metadata={
                    self._user_id_key(): user_id
                    if user_id is not None else self._user_id_default(),
                },
                gate_id=gate_id,
            ))
        except ApproverRefusedError:
            return DecisionRefused(APPROVAL_ROUTED_NOTICE)   # the inbox already logged the refusal with the platform metadata
        except StaleGateError:
            return DecisionRefused(APPROVAL_STALE_NOTICE)    # and this one, too
        return True

    async def _handle_text_reply(
        self, *,
        workspace_id: str, session_id: str, tool_call_id: str,
        text: str,
        user_id: Any = None,
        gate_id: str | None = None,
    ) -> "bool | DecisionRefused":
        """Relay a free-text ask_user reply to the inbox.

        ``gate_id`` is the prompt the reply was correlated to. A reply to a replaced prompt answers nothing and returns a
        falsy :class:`DecisionRefused` to tell the person; ``True`` otherwise.
        """
        from primer.model.ask_choices import ChoicesAnswerRefusedError
        from primer.session.gate_token import StaleGateError

        try:
            await self._inbox.handle_response(ResponseEnvelope(
                kind="ask_user",
                workspace_id=workspace_id, session_id=session_id,
                tool_call_id=tool_call_id,
                response=text, decision=None, reason=None,
                platform_metadata={
                    self._user_id_key(): user_id
                    if user_id is not None else self._user_id_default(),
                },
                gate_id=gate_id,
            ))
        except StaleGateError:
            return DecisionRefused(QUESTION_STALE_NOTICE)    # the inbox already logged the refusal
        except ChoicesAnswerRefusedError as refused:
            # The question is still open: the reply was not an answer, so the correlation must stay.
            return DecisionRefused(refused.notice, keep_open=True)
        return True

    async def _map_session_thread(self, anchor: str, *, workspace_id: str, session_id: str) -> None:
        """Map a thread the bot opened for a session to it, so a reply there steers it. Best effort.

        Never for a shared anchor (a workspace's or a binding's thread).
        """
        if self._sp is None or not anchor:
            return
        from primer.channel.correlation import CorrelationStore
        try:
            await CorrelationStore(self._sp).upsert_thread_session(
                channel_id=self._channel.id, anchor=anchor, workspace_id=workspace_id, session_id=session_id,
            )
        except Exception:  # noqa: BLE001 - the mapping is best effort; the post must not fail on it
            logger.warning("channel: failed to map thread %s to session %s", anchor, session_id, exc_info=True)

    # -- shared inbound routing --------------------------------------------

    async def collect_inbound_media(self, raw: Any) -> list:
        """Artifact-backed media parts of one raw inbound message; none by default, platform adapters override."""
        del raw
        return []

    def _inbound_router(self):
        """A :class:`ChannelInboundRouter`, or ``None`` without a storage provider."""
        if self._sp is None:
            return None
        from primer.channel.correlation import CorrelationStore
        from primer.channel.inbound_router import ChannelInboundRouter
        return ChannelInboundRouter(
            self._sp, CorrelationStore(self._sp), event_bus=self._bus,
            claim_engine=self._claim_engine,
            scheduler=getattr(self, "_scheduler", None),
            workspace_registry=getattr(self, "_workspace_registry", None),
            artifact_registry=getattr(self, "_artifacts", None),
            stt_registry=getattr(self, "stt_registry", None),
        )

    # -- shared outbound-media fan-out -------------------------------------

    async def _send_media_parts(self, target: Any, parts: list) -> int:
        """Upload every part that carries bytes to ``target`` via :meth:`_send_media_part`; returns the count sent."""
        sent = 0
        for part in parts:
            data = getattr(part, "data", None)
            if not data:
                continue
            await self._send_media_part(target, part)
            sent += 1
        return sent

    async def _send_media_part(self, target: Any, part: Any) -> None:
        """Upload one media part to *target*. Provider-specific."""
        raise NotImplementedError


__all__ = [
    "ask_choices_listing",
    "attribution_header",
    "BoundedDict",
    "ChannelAdapter",
    "DEFAULT_CACHE_MAXSIZE",
    "PromptEnvelope",
    "ResponseEnvelope",
    "provider_supports_threads",
    "split_text",
    "utf16_fit",
]
