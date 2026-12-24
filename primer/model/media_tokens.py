"""One flat token estimate per media block, shared by the heuristic and native counters so a native count never comes
out below the estimate.

In the model layer so the agent layer need not import the adapters.
"""

from __future__ import annotations

from collections.abc import Sequence

from primer.model.chat import (
    AudioPart,
    DocumentPart,
    ExtendedPart,
    ImagePart,
    Message,
    Part,
    VideoPart,
)

IMAGE_TOKENS = 1_000  # Anthropic / OpenAI ballpark
DOCUMENT_TOKENS = 2_000  # PDF page average
AUDIO_VIDEO_TOKENS = 1_500
OTHER_EXTENDED_TOKENS = 500


def media_tokens(part: Part) -> int | None:
    """The flat estimate for a media part, or ``None`` if it is not media."""
    if isinstance(part, ImagePart):
        return IMAGE_TOKENS
    if isinstance(part, DocumentPart):
        return DOCUMENT_TOKENS
    if isinstance(part, ExtendedPart):
        if isinstance(part.extended, (AudioPart, VideoPart)):
            return AUDIO_VIDEO_TOKENS
        return OTHER_EXTENDED_TOKENS
    return None


def split_media(messages: Sequence[Message]) -> tuple[list[Message], int]:
    """``(messages without media parts, estimate of what was removed)``; an emptied message is dropped (it needs one
    part).
    """
    kept: list[Message] = []
    estimate = 0
    for msg in messages:
        parts = []
        for part in msg.parts:
            media = media_tokens(part)
            if media is None:
                parts.append(part)
            else:
                estimate += media
        if not parts:
            continue
        kept.append(msg if len(parts) == len(msg.parts) else msg.model_copy(update={"parts": parts}))
    return kept, estimate


__all__ = [
    "AUDIO_VIDEO_TOKENS",
    "DOCUMENT_TOKENS",
    "IMAGE_TOKENS",
    "OTHER_EXTENDED_TOKENS",
    "media_tokens",
    "split_media",
]
