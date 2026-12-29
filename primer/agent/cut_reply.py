"""A reply the model's length limit cut. Without a cap of the agent's own the loop asks for the rest and joins the
pieces into one message with one ``Done``; with one, or where the reply is handed on as a result, half a reply is a
failure.
"""

from __future__ import annotations

from collections.abc import Sequence

from primer.model.chat import (
    Done,
    Error,
    Message,
    StreamEvent,
    TextPart,
    ToolCallEnd,
    ToolCallStart,
    TurnStreamFailure,
)

#: Closes the outgoing prompt of the call that asks for the rest, after the reply so far. Never kept in history.
CUT_REPLY_NOTICE = (
    "Your last reply was cut off at the output length limit. Write the rest of it, starting exactly where it stops: "
    "no preamble, no apology and nothing you have already written."
)
#: Closes the outgoing prompt of a turn that starts on the model's own last message. Never kept in history.
RESTARTED_NOTICE = (
    "You were started again without a new message. If your last reply was cut off or work is left, go on from where you "
    "stopped. If nothing is left, give your final answer."
)
#: The answer to a tool call the length limit cut before its arguments were whole.
CUT_CALL_REFUSAL = (
    "not run: your tool call was cut off by the output length limit before its arguments were complete. Send a "
    "shorter call, for example by writing a large file in parts."
)
#: The stop reasons that leave a reply unfinished, in the words a failure says them.
CUT_STOP_REASONS = {
    "max_tokens": "the reply was cut off at the output length limit",
    "content_filter": "the model provider's content filter stopped the reply",
}
# How much of the end of the reply is looked for earlier in it.
_REPEAT_WINDOW = 500


def so_far(text: str) -> Message:
    return Message(role="assistant", parts=[TextPart(text=text)])


def joined(text: str, message: Message) -> Message:
    """``message`` with ``text`` in front of its first text part, as the one reply they are."""
    parts = list(message.parts)
    at = next((i for i, part in enumerate(parts) if isinstance(part, TextPart)), None)
    if at is None:
        parts.insert(0, TextPart(text=text))
    else:
        parts[at] = parts[at].model_copy(update={"text": text + parts[at].text})
    return message.model_copy(update={"parts": parts})


def repeats(before: str, piece: str) -> bool:
    """Whether the reply with ``piece`` ends on text it already holds: a model going round would be asked for ever. The
    window reaches back over short pieces, so a closing bracket is no repeat and a short loop still becomes one.
    """
    whole = before + piece
    return whole[-_REPEAT_WINDOW:] in whole[:-_REPEAT_WINDOW]


def adds_nothing(before: str, piece: str) -> bool:
    """Whether ``piece`` is blank or only text the reply already has: the model began again instead of going on."""
    return not piece.strip() or piece in before or (bool(before) and repeats(before, piece))


def repeated_reply(message: Message, rounds: int) -> TurnStreamFailure:
    error = Error(
        code="repeated_reply",
        message="the model's reply kept being cut off and it started to repeat itself, so the turn was stopped",
        fatal=True,
    )
    return TurnStreamFailure(error, partial_messages=[message], rounds_completed=rounds)


def unfinished_call_ends(events: Sequence[StreamEvent]) -> list[ToolCallEnd]:
    """An empty end for each call the stream started and never finished, so it is answered as cut, not dropped."""
    ended = {event.id for event in events if isinstance(event, ToolCallEnd)}
    return [
        ToolCallEnd(id=event.id, arguments={}, index=event.index)
        for event in events
        if isinstance(event, ToolCallStart) and event.id not in ended
    ]


def refuse_a_cut_result(done: Done | None, message: Message, rounds: int) -> None:
    """A graph node and a subagent hand their reply on as a result, and half a reply is none."""
    if done is not None and done.stop_reason in CUT_STOP_REASONS:
        error = Error(code=done.stop_reason, message=CUT_STOP_REASONS[done.stop_reason], fatal=True)
        raise TurnStreamFailure(error, partial_messages=[message], rounds_completed=rounds)
