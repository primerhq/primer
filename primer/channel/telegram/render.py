"""Message + tag helpers for the Telegram adapter.

Messages are rendered with Telegram's HTML ``parse_mode``. Reply
correlation no longer embeds a visible ``[primer:...]`` token in the
text: text replies are matched by the id of the message they reply to
(see the adapter's reply-target cache), and the Approve/Reject buttons
carry their tag invisibly in ``callback_data``.
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from primer.channel.adapter import (
    PromptEnvelope,
    ask_choices_listing,
    utf16_fit,
)

# Telegram text is at most 4096 UTF-16 units after entities parsing (core.telegram.org/bots/api#sendmessage);
# keep args well under it, as Slack and Discord do.
_ARGS_MAX = 3500


def compute_tag(
    *, workspace_id: str, session_id: str, tool_call_id: str, gate_id: str | None = None,
) -> str:
    """Deterministic 16-char base64url tag from the three IDs, and the gate id when there is one.

    Still used for the Approve/Reject button ``callback_data`` (invisible
    to the user, <= 64 bytes per Telegram's limit, so the gate id cannot ride in it).
    Hashing it in gives each gate its own tag (C-033): the provider repeats a
    tool_call_id across rounds, and a later prompt under the same one used to overwrite
    the earlier button's cache entry. A prompt with no gate id hashes exactly as before.
    """
    raw = (f"{workspace_id}|{session_id}|{tool_call_id}" + (f"|{gate_id}" if gate_id else "")).encode()
    digest = hashlib.sha256(raw).digest()[:12]
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _esc(s: str) -> str:
    """Escape the three characters Telegram HTML treats specially."""
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_ask_user_message(
    *, chat_id: str, envelope: PromptEnvelope,
) -> dict[str, Any]:
    text = "\U0001F535 <b>Primer · input needed</b>\n\n" + _esc(envelope.prompt)
    if envelope.ask_choices:
        # Numbered options: the person replies with the number(s); the inbox
        # (primer.channel.inbox) reads the reply into the {choices, other} answer.
        text += "\n\n" + "\n".join(_esc(line) for line in ask_choices_listing(envelope))
    text += "\n\n<i>↳ Reply to this message to answer.</i>"
    return {"chat_id": int(chat_id), "text": text, "parse_mode": "HTML"}


def ask_user_parts_text(parts: list[str]) -> list[str]:
    """The Telegram HTML of a split choices question, one text per post.

    ``parts`` is the PLAIN question content (prompt plus the numbered
    listing) cut by the adapter's ``split_text``: the header rides the first
    part and the reply hint the last, and each part is escaped on its own, so
    a long question posts in consecutive under-cap messages with the list in
    order. One part is the single-message shape.
    """
    out: list[str] = []
    for i, part in enumerate(parts):
        text = _esc(part)
        if i == 0:
            text = "\U0001F535 <b>Primer · input needed</b>\n\n" + text
        if i == len(parts) - 1:
            text += "\n\n<i>↳ Reply to this message to answer.</i>"
        out.append(text)
    return out


def build_tool_approval_message(
    *, chat_id: str, envelope: PromptEnvelope,
) -> dict[str, Any]:
    tag = compute_tag(
        workspace_id=envelope.workspace_id,
        session_id=envelope.session_id,
        tool_call_id=envelope.tool_call_id,
        gate_id=envelope.gate_id,
    )
    lines = ["\U0001F7E1 <b>Primer · approval needed</b>", ""]
    if envelope.tool_name:
        lines.append(f"Run tool <b>{_esc(envelope.tool_name)}</b>")
        if envelope.tool_args:
            pretty = json.dumps(envelope.tool_args, indent=2, ensure_ascii=False)
            fit = utf16_fit(pretty, _ARGS_MAX)
            if fit < len(pretty):
                pretty = pretty[:fit] + "\n... (truncated)"
            lines.append(f"<pre>{_esc(pretty)}</pre>")
    else:
        # Fallback: render the pre-built prompt string.
        lines.append(_esc(envelope.prompt))
    return {
        "chat_id": int(chat_id),
        "text": "\n".join(lines),
        "parse_mode": "HTML",
        "reply_markup": {
            "inline_keyboard": [[
                {"text": "✅ Approve", "callback_data": f"a:{tag}"},
                {"text": "❌ Reject",  "callback_data": f"r:{tag}"},
            ]],
        },
    }


def build_rejection_prompt() -> dict[str, Any]:
    """The force_reply follow-up that collects a rejection reason.

    No visible token: the caller caches this message's id as a
    reject-kind reply target, so the user's reply is correlated by the
    message it replies to.
    """
    return {
        "text": (
            "✏️ <b>Reason for rejecting?</b>\n\n"
            "<i>↳ Reply to this message with a short reason.</i>"
        ),
        "parse_mode": "HTML",
        "reply_markup": {"force_reply": True, "selective": True},
    }


__all__ = [
    "ask_user_parts_text",
    "build_ask_user_message",
    "build_rejection_prompt",
    "build_tool_approval_message",
    "compute_tag",
]
