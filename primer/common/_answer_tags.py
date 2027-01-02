"""Reads the parts of an answer: JSX tags with a fixed set of names, by the rules of the console's ``answer-parts/read.ts``.

Only reads. A value is a literal; whatever is not one stays the text it was written as.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

BLOCK_PARTS = frozenset(
    {
        "Callout",
        "Card",
        "Chart",
        "Columns",
        "Connect",
        "Details",
        "Progress",
        "Stat",
        "Step",
        "Steps",
        "Tab",
        "Table",
        "Tabs",
    }
)
INLINE_PARTS = frozenset({"Badge", "Reply"})
_NAMES = BLOCK_PARTS | INLINE_PARTS

MAYBE_PART = re.compile(rf"<(?:{'|'.join(sorted(_NAMES))})(?=[\s/>]|\Z)")
_NAME = re.compile(r"<([A-Z][A-Za-z]*)(?=[\s/>]|\Z)")
_CLOSE = re.compile(r"</([A-Z][A-Za-z]*)\s*>")
_PROP = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_SPACE = re.compile(r"\s*")
_NUMBER = re.compile(r"-?[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+)?")
_WORD = re.compile(r"true|false|null|undefined")
_FENCE = re.compile(r"[ \t]*(`{3,}|~{3,})")
_TICKS = re.compile(r"`+")
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r"}
_HEX = re.compile(r"u([0-9a-fA-F]{4})")
# Lists and objects nest this deep at most: the text is untrusted.
_MAX_NESTING = 20


@dataclass(frozen=True)
class Part:
    name: str
    props: dict[str, Any]
    inner: str
    start: int
    end: int


@dataclass
class Budget:
    """What all tag reads of one call may still look at, so openers that never close cannot cost quadratic time."""

    left: int


class _Unfinished(Exception):
    """The text ended before the thing did."""


class _NotLiteral(Exception):
    """It is there and it is not a literal."""


@dataclass(frozen=True)
class _Tag:
    name: str
    props: dict[str, Any]
    end: int
    self_closing: bool


def _skip_space(text: str, at: int) -> int:
    return _SPACE.match(text, at).end()


def _read_string(text: str, at: int) -> tuple[str, int]:
    quote, out, i, surrogates = text[at], [], at + 1, False
    while i < len(text):
        ch = text[i]
        if ch == quote:
            value = "".join(out)
            if surrogates:  # a pair written as two escapes is one character
                value = value.encode("utf-16", "surrogatepass").decode(
                    "utf-16", "replace"
                )
            return value, i + 1
        if ch == "\\":
            if i + 1 >= len(text):
                break
            code = _HEX.match(text, i + 1)
            out.append(
                chr(int(code[1], 16))
                if code
                else _ESCAPES.get(text[i + 1], text[i + 1])
            )
            surrogates = surrogates or code is not None
            i += 6 if code else 2
            continue
        if quote == "`" and text.startswith("${", i):
            raise _NotLiteral
        out.append(ch)
        i += 1
    raise _Unfinished


def _after_item(text: str, at: int, closer: str) -> int:
    """Past the comma after an item of a list or object; ``closer`` or a comma must follow."""
    i = _skip_space(text, at)
    if i >= len(text):
        raise _Unfinished
    if text[i] == ",":
        return _skip_space(text, i + 1)
    if text[i] != closer:
        raise _NotLiteral
    return i


def _read_list(text: str, at: int, depth: int) -> tuple[list, int]:
    value: list = []
    i = _skip_space(text, at + 1)
    while not text.startswith("]", i):
        item, end = _read_literal(text, i, depth + 1)
        value.append(item)
        i = _after_item(text, end, "]")
    return value, i + 1


def _read_key(text: str, at: int) -> tuple[str, int]:
    if text[at] in "\"'":
        return _read_string(text, at)
    word = _PROP.match(text, at)
    if word is None:
        raise _NotLiteral
    return word[0], word.end()


def _read_object(text: str, at: int, depth: int) -> tuple[dict, int]:
    value: dict = {}
    i = _skip_space(text, at + 1)
    while not text.startswith("}", i):
        if i >= len(text):
            raise _Unfinished
        key, end = _read_key(text, i)
        i = _skip_space(text, end)
        if i >= len(text):
            raise _Unfinished
        if text[i] != ":":
            raise _NotLiteral
        value[key], end = _read_literal(text, _skip_space(text, i + 1), depth + 1)
        i = _after_item(text, end, "}")
    return value, i + 1


def _read_literal(text: str, at: int, depth: int) -> tuple[Any, int]:
    if at >= len(text):
        raise _Unfinished
    ch = text[at]
    if depth > _MAX_NESTING:
        raise _NotLiteral
    if ch in "\"'`":
        return _read_string(text, at)
    if ch == "[":
        return _read_list(text, at, depth)
    if ch == "{":
        return _read_object(text, at, depth)
    number = _NUMBER.match(text, at)
    if number:
        value = float(number[0])
        whole = number[1] is None and number[2] is None and abs(value) < 2**53
        return (int(value) if whole else value), number.end()
    word = _WORD.match(text, at)
    if word is None:
        raise _NotLiteral
    return {"true": True, "false": False}.get(word[0]), word.end()


def _closing_brace(text: str, at: int) -> int:
    """The brace that closes the one at ``at``; braces in strings do not count."""
    depth, i = 0, at
    while i < len(text):
        ch = text[i]
        if ch in "\"'`":
            i = text.find(ch, i + 1)
            if i == -1:
                raise _Unfinished
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise _Unfinished


def _read_braced(text: str, at: int) -> tuple[Any, int]:
    try:
        value, end = _read_literal(text, _skip_space(text, at + 1), 0)
        end = _skip_space(text, end)
        if end >= len(text):
            raise _Unfinished
        if text[end] == "}":
            return value, end + 1
    except _NotLiteral:
        pass
    end = _closing_brace(text, at) + 1
    return text[at:end], end


def _read_value(text: str, at: int) -> tuple[Any, int] | None:
    """An attribute's value, or None when what follows ``=`` cannot be one."""
    if at >= len(text):
        raise _Unfinished
    if text[at] == "{":
        return _read_braced(text, at)
    if text[at] not in "\"'":
        return None
    # As in JSX, a backslash in a quoted attribute is a backslash.
    end = text.find(text[at], at + 1)
    if end == -1:
        raise _Unfinished
    return text[at + 1 : end], end + 1


def _read_open_tag(text: str, at: int) -> tuple[_Tag | None, int]:
    """The tag at ``at`` (None if none of ours starts there or it is malformed) and how far the read went."""
    found = _NAME.match(text, at)
    if found is None or found[1] not in _NAMES:
        return None, at + 1
    name, props, i = found[1], {}, found.end()
    while True:
        i = _skip_space(text, i)
        if i >= len(text):
            raise _Unfinished
        if text[i] == ">":
            return _Tag(name, props, i + 1, False), i + 1
        if text[i] == "/":
            if i + 1 >= len(text):
                raise _Unfinished
            return (
                _Tag(name, props, i + 2, True) if text[i + 1] == ">" else None
            ), i + 2
        prop = _PROP.match(text, i)
        if prop is None:
            return None, i
        i = _skip_space(text, prop.end())
        if not text.startswith("=", i):
            props[prop[0]] = True
            continue
        read = _read_value(text, _skip_space(text, i + 1))
        if read is None:
            return None, i
        props[prop[0]], i = read


def _skip_code(text: str, at: int) -> int:
    """Where the code that starts at ``at`` ends, or ``at`` if none starts there: a tag in code is code."""
    if at == 0 or text[at - 1] == "\n":
        fence = _FENCE.match(text, at)
        if fence:
            mark = fence[1]
            closer = re.compile(
                rf"\n[ \t]*{mark[0]}{{{len(mark)},}}[ \t]*(?=\n|\Z)"
            ).search(text, at)
            return closer.end() if closer else len(text)
    if text[at] != "`":
        return at
    run = _TICKS.match(text, at).end() - at
    # A span ends at a run of the same length on the same line.
    found = re.compile(rf"\n|(?<!`)`{{{run}}}(?!`)").search(text, at + run)
    return at + run if found is None or found[0] == "\n" else found.end()


def _scan(
    text: str, budget: Budget
) -> tuple[dict[int, _Tag], dict[int, tuple[int, int]]]:
    """Every open tag outside code, by position, and the closer of each that has one, found in one pass."""
    tags: dict[int, _Tag] = {}
    closers: dict[int, tuple[int, int]] = {}
    open_tags: dict[str, list[int]] = {name: [] for name in _NAMES}
    i = 0
    while i < len(text) and budget.left > 0:
        after = _skip_code(text, i)
        if after > i:
            i = after
            continue
        if text[i] != "<":
            i += 1
            continue
        close = _CLOSE.match(text, i)
        if close and close[1] in _NAMES:
            if open_tags[close[1]]:
                closers[open_tags[close[1]].pop()] = (i, close.end())
            i = close.end()
            continue
        try:
            tag, reached = _read_open_tag(text, i)
        except _Unfinished:
            # The rest of the text is inside this tag: nothing open before it can close.
            for stack in open_tags.values():
                stack.clear()
            tag, reached = None, len(text)
        budget.left -= reached - i
        if tag is None:
            i += 1
            continue
        tags[i] = tag
        if not tag.self_closing:
            open_tags[tag.name].append(i)
        i = tag.end
    return tags, closers


def starts_line(text: str, at: int, floor: int) -> bool:
    """True when only indentation stands between ``at`` and the start of its line or the end of the block part before."""
    while at > floor and text[at - 1] in " \t\r":
        at -= 1
    return at == floor or text[at - 1] == "\n"


def find_parts(text: str, budget: Budget) -> list[Part]:
    """The outermost closed parts of ``text``, in order. A block part counts only where a line starts."""
    tags, closers = _scan(text, budget)
    parts: list[Part] = []
    end = block_end = 0
    for start, tag in tags.items():
        close = None if tag.self_closing else closers.get(start)
        if start < end or (close is None and not tag.self_closing):
            continue
        if tag.name in BLOCK_PARTS:
            if not starts_line(text, start, block_end):
                continue
            block_end = tag.end if close is None else close[1]
        inner = "" if close is None else text[tag.end : close[0]]
        end = tag.end if close is None else close[1]
        parts.append(Part(tag.name, tag.props, inner, start, end))
    return parts
