"""The finish check (``Agent.turn_continuation_steps``): the words it asks in, and what its reply means for the message
it asked about. Only the message that ends a turn is delivered, so a remark about the work must never replace it.
"""

from __future__ import annotations

import json
import re
from typing import Any

from primer.model.chat import Done, Message, ReasoningDelta, StreamEvent, TextDelta, TextPart

#: Asked on the outgoing prompt of the check round only, never kept in history.
TURN_CONTINUATION_NOTICE = (
    "Your last message would end the turn. Before it can stand, check the whole task once more: read what "
    "you were asked from the start and list everything it requires. What evidence in this conversation "
    "proves each item? What is missing or unproved? If anything is, continue working with tool calls "
    "instead of ending the turn. What you handed to another session, a wait or a person is not missing: "
    "its result arrives as a message. Only the message that ends the turn is "
    "delivered. If your last message stands as the complete answer, say so and it is delivered as you "
    "wrote it. If it must change, start with New answer: and write the whole answer again, not only what "
    "changed. If you have exhausted the meaningful courses of action, the delivered answer must say what "
    "you tried and why it is stuck."
)

#: The same under a ``response_format``: the reply has room for the answer only, so the answer is what it asks for.
FORMAT_CONTINUATION_NOTICE = (
    "Your last message would end the turn. Check the whole task once more first: read what you were asked from "
    "the start and list everything it requires. What evidence in this conversation proves each item, and what "
    "is missing or unproved? What you handed to another session, a wait or a person is not missing: its result "
    "arrives as a message. If anything is missing or unproved, continue working with tool calls instead of "
    "ending the turn. Otherwise write the complete answer again in the required format and nothing else, "
    "corrected where it must change: only the message that ends the turn is delivered."
)

#: Closes the outgoing prompt of every later round of a checked turn.
AFTER_CHECK_NOTE = (
    "The message that ends this turn replaces the one you wrote before, and only it is delivered: make it "
    "the complete answer, not only what changed."
)

# The agreed words at the start of a line, never inside one or in a quote, with the markdown a model puts round them.
_NEW_ANSWER = re.compile(
    r"^[^\S\n]*(?:#+\s*)?([*_`]{0,3})new answer\s*(?:\1\s*:|:(?:\1)?)\s*", re.IGNORECASE | re.MULTILINE,
)
# What a model writes after the words when it has no new answer: nothing, or one of these, alone or with a line that
# points at the earlier message ("not needed, the previous one stands").
_NO_NEW_ANSWER = re.compile(
    r"[\W_]*(?:(?:none|n/a|not (?:needed|necessary|required|applicable)|unchanged|no changes?(?: needed)?)"
    r"(?:[\W_]*|\s*[^\w\s](?>[^\n]*?\b(?:stands?|above|previous|earlier)\b)[^\n]*+\s*+))?", re.IGNORECASE,
)


class HeldCheck:
    """The questioned message's ``Done`` and the reply's content, held until the reply's meaning is known. Every exit
    that keeps the reply must :meth:`release` first, or the log loses the ``Done``.
    """

    def __init__(self) -> None:
        self.active = False
        self.done: Done | None = None
        self.reply: list[StreamEvent] = []

    def hold(self, done: Done | None) -> None:
        self.active, self.done, self.reply = True, done, []

    def release(self) -> list[StreamEvent]:
        """The held events in the order they happened; nothing is held after."""
        events = ([] if self.done is None else [self.done]) + self.reply
        self.active, self.done, self.reply = False, None, []
        return events


def message_text(message: Message) -> str:
    return "".join(part.text for part in message.parts if isinstance(part, TextPart))


async def judge_reply(
    message: Message, events: list[StreamEvent], response_format: Any,
) -> tuple[Message, list[StreamEvent]] | None:
    """The reply as the message that replaces the questioned one, with its events, or ``None`` when the questioned one
    stands. What precedes the agreed words is a remark, logged as reasoning. A ``response_format`` leaves no room for
    the words, so there a reply that fits it replaces.
    """
    text = message_text(message)
    if response_format is not None:
        return (message, events) if await _fits(text, response_format) else None
    # An odd number of fences before the words puts them inside a code block.
    words = next((m for m in _NEW_ANSWER.finditer(text) if text.count("```", 0, m.start()) % 2 == 0), None)
    if words is None:
        return None
    if _NO_NEW_ANSWER.fullmatch(text, words.end()):
        return None
    remark = text[: words.start()].strip()
    lead = [ReasoningDelta(index=0, text=remark + "\n\n")] if remark else []
    kept = _cut(message.parts, TextPart, words.end())
    return message.model_copy(update={"parts": kept}), lead + _cut(events, TextDelta, words.end())


def _cut(items: list, kind: type, count: int) -> list:
    """``items`` without the first ``count`` characters of those of ``kind``."""
    out = []
    for item in items:
        if count and isinstance(item, kind):
            rest, count = item.text[count:], max(0, count - len(item.text))
            if rest:
                out.append(item.model_copy(update={"text": rest}))
        else:
            out.append(item)
    return out


async def _fits(text: str, response_format: Any) -> bool:
    # Imported here: jsonschema is heavy, and the graph package imports the loop that imports this module.
    import jsonschema

    from primer.common.bounded_jsonschema import validate_bounded_off_loop
    from primer.common.user_regex import UserRegexError, UserRegexTimeout
    from primer.graph._agent_node import _strip_json_fences

    schema = response_format if isinstance(response_format, dict) else response_format.model_json_schema()
    try:
        await validate_bounded_off_loop(json.loads(_strip_json_fences(text)), schema)
    except (ValueError, UserRegexError, UserRegexTimeout, jsonschema.ValidationError, jsonschema.SchemaError):
        return False
    return True
