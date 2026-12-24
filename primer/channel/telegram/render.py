"""Telegram message and tag helpers (HTML ``parse_mode``).

Text replies are matched by the message they reply to; buttons carry their tag in ``callback_data``.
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
    """A deterministic 16-character tag for the button ``callback_data`` (64 bytes at most).

    The gate id is hashed in: providers repeat tool_call_ids, and a later prompt must not overwrite an earlier button.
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
    """One HTML text per post of a split question: header on the first, reply hint on the last, each escaped alone."""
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
    """The force_reply prompt for a rejection reason; the reply is matched by this message's id."""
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
