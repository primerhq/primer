"""The answer shape of an ``ask_user`` prompt with ``choices``.

A choices question is answered with ``{"choices": [<label>, ...], "other":
<text> | null}``. The console builds that object directly; a chat channel
builds it from the person's reply (a number, or numbers separated by
commas or spaces when the question allows several).
``validate_choices_answer`` enforces the rules the respond route answers
422 for; ``parse_choices_reply`` reads one text reply into the same object.
"""

from __future__ import annotations

import re
from typing import Any


class ChoicesAnswerRefusedError(Exception):
    """A channel reply cannot be read as an answer to a choices question.

    ``notice`` is what the person who replied is told; the question stays
    open (nothing is published, nothing is cleared).
    """

    __slots__ = ("notice",)

    def __init__(self, notice: str) -> None:
        super().__init__(notice)
        self.notice = notice


def _labels(choices: list[dict[str, Any]]) -> list[str]:
    return [c["label"] for c in choices]


def validate_choices_answer(
    answer: Any,
    choices: list[dict[str, Any]],
    *,
    multiple: bool,
    allow_other: bool,
) -> dict[str, Any]:
    """Validate ``answer`` as the answer to this question and return it normalised.

    The rules: an object carrying only ``choices`` (a list of the question's
    labels, each at most once) and ``other`` (a string or null, only when the
    question allows it); at least one pick or a non-empty other; at most one
    of them in total when the question is single. The returned object is the
    full ``{choices, other}`` shape with ``other`` stripped - a blank one
    becomes null - so the caller stores and resumes exactly that.
    """
    if not isinstance(answer, dict):
        raise ValueError("the answer must be an object {choices: [...], other: ...}")
    unknown = set(answer) - {"choices", "other"}
    if unknown:
        raise ValueError(
            f"the answer may only carry choices and other; got {sorted(unknown)}"
        )
    picked = answer.get("choices") or []
    if not isinstance(picked, list) or not all(isinstance(label, str) for label in picked):
        raise ValueError("choices must be a list of the question's labels")
    presented = _labels(choices)
    for label in picked:
        if label not in presented:
            raise ValueError(f"{label!r} is not one of this question's choices")
    if len(set(picked)) != len(picked):
        raise ValueError("a choice is named twice")
    other = answer.get("other")
    if other is not None and not isinstance(other, str):
        raise ValueError("other must be a string or null")
    if other is not None and not allow_other:
        raise ValueError("this question has no write-your-own answer")
    other_text = (other or "").strip()
    if not picked and not other_text:
        raise ValueError("answer with at least one choice")
    if not multiple and (len(picked) + (1 if other_text else 0)) > 1:
        raise ValueError("this question takes a single answer")
    return {"choices": picked, "other": other_text or None}


_NUM_TOKEN = re.compile(r"^\d+$")


def parse_choices_reply(
    text: str,
    choices: list[dict[str, Any]],
    *,
    multiple: bool,
    allow_other: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    """Read one text reply for a choices question.

    Returns ``(answer, None)`` when the reply is an answer (the same object
    the console posts) and ``(None, notice)`` for the person to be told when
    it is not (the question stays open). A reply whose tokens are all 1-based
    numbers picks those choices; any other text is the write-your-own answer
    when the question allows one.
    """
    presented = _labels(choices)
    stripped = (text or "").strip()
    if not stripped:
        return None, "Please answer with a number."
    tokens = [token for token in re.split(r"[,\s]+", stripped) if token]
    if all(_NUM_TOKEN.match(token) for token in tokens):
        indices = [int(token) for token in tokens]
        if any(i < 1 or i > len(presented) for i in indices):
            return None, "Please answer with a number."
        if not multiple and len(set(indices)) > 1:
            return None, "This question takes a single number."
        picked: list[str] = []
        for i in indices:
            label = presented[i - 1]
            if label not in picked:
                picked.append(label)
        return {"choices": picked, "other": None}, None
    if allow_other:
        return {"choices": [], "other": stripped}, None
    return None, "Please answer with a number."


__all__ = [
    "ChoicesAnswerRefusedError",
    "parse_choices_reply",
    "validate_choices_answer",
]
