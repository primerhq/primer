"""The text of a message or of a tool result."""

from __future__ import annotations

from primer.model.chat import TextPart


def message_text(message) -> str:
    return "".join(p.text for p in message.parts if isinstance(p, TextPart))


def result_text(result) -> str:
    return "".join(getattr(part, "text", "") for part in result.content)
