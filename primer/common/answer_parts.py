"""The plain markdown form of an answer's parts, for places that cannot draw them: channels, webhooks, pages."""

from __future__ import annotations

import json
import math
import re
from typing import Any

from primer.common._answer_tags import (
    BLOCK_PARTS,
    INLINE_PARTS,
    MAYBE_PART,
    Budget,
    Part,
    find_parts,
    starts_line,
)

_MAX_DEPTH = 10
# A table is rows times columns, so a short text could ask for a huge one.
_MAX_CELLS = 20_000
_TITLES = {
    "Callout": ("title",),
    "Card": ("title", "label"),
    "Chart": ("title", "label"),
    "Details": ("title", "summary", "label"),
    "Step": ("title", "label"),
    "Tab": ("title", "label", "name"),
    "Table": ("title", "caption"),
}
_NUMBER_WORD = re.compile(
    r"\s*[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\s*"
)
_BLANK_LINES = re.compile(r"\A(?:[ \t\r]*\n)+")
_LINE_END = re.compile(r"[ \t\r]*(?=\n|\Z)")


def plain_answer(text: str) -> str:
    """``text`` with each part written as plain markdown. Text without a part comes back as the same object."""
    if not MAYBE_PART.search(text):
        return text
    plain = _render(text, 1, Budget(16 * len(text) + 10_000))
    # An answer of empty parts keeps its tags: a platform refuses an empty post.
    return plain if plain.strip() and plain != text else text


def _render(text: str, depth: int, budget: Budget, numbered: bool = False) -> str:
    if depth > _MAX_DEPTH:
        return text
    parts = find_parts(text, budget)
    return _join(_chunks(text, parts, depth, budget, numbered)) if parts else text


def _chunks(
    text: str, parts: list[Part], depth: int, budget: Budget, numbered: bool
) -> list[tuple[str, bool]]:
    """``text`` cut into (piece, is a block) with each part that has a plain form replaced by it."""
    chunks: list[tuple[str, bool]] = []
    stats: list[str] = []
    own_line = _replies_on_their_own(text, parts)
    at = step = 0
    for part in parts:
        stat = _stat(part) if part.name == "Stat" else None
        plain = stat if part.name == "Stat" else _form(part, depth, budget)
        if plain is None:
            continue
        between, at = text[at : part.start], part.end
        if stat is not None and stats and not between.strip():
            stats.append(stat)
            continue
        _flush_stats(chunks, stats)
        chunks.append(("" if own_line.get(part.start) else between, False))
        if stat is not None:
            stats.append(stat)
            continue
        if numbered and part.name == "Step":
            step += 1
            plain = _numbered(step, plain)
        if part.start in own_line:
            plain = f"{own_line[part.start]}- {plain}"
        chunks.append((plain, part.name in BLOCK_PARTS))
    _flush_stats(chunks, stats)
    chunks.append((text[at:], False))
    return chunks


def _flush_stats(chunks: list[tuple[str, bool]], stats: list[str]) -> None:
    """One figure is a line of its own, several in a row are a list."""
    if stats:
        chunks.append(
            (
                stats[0]
                if len(stats) == 1
                else "\n".join(f"- {line}" for line in stats),
                True,
            )
        )
        stats.clear()


def _join(chunks: list[tuple[str, bool]]) -> str:
    """The pieces in order, with one blank line on each side of a block."""
    out, after_block = "", False
    for chunk, block in chunks:
        if after_block and not block:
            head = _BLANK_LINES.match(chunk)
            chunk = chunk[head.end() :] if head else chunk.lstrip(" \t")
            if not chunk.strip():
                continue
        if block or after_block:
            out = "\n\n".join(piece for piece in (out.rstrip(), chunk) if piece)
        else:
            out += chunk
        after_block = block
    return out


def _replies_on_their_own(text: str, parts: list[Part]) -> dict[int, str]:
    """The replies with nothing but replies on their line, by position, each with the line break it still needs."""
    found: dict[int, str] = {}
    row: list[int] = []
    for part, after in zip(parts, [*parts[1:], None], strict=True):
        if part.name != "Reply" or not (row or starts_line(text, part.start, 0)):
            row = []
            continue
        row.append(part.start)
        if after is not None and after.name == "Reply" and not text[part.end : after.start].strip(" \t"):
            continue
        if _LINE_END.match(text, part.end):
            found.update({start: "\n" if at else "" for at, start in enumerate(row)})
        row = []
    return found


def _form(part: Part, depth: int, budget: Budget) -> str | None:
    """The plain markdown of one part, or None to leave it as written."""
    if part.name in INLINE_PARTS:
        inner = (
            _render(part.inner, depth + 1, budget)
            if part.name == "Badge"
            else part.inner
        )
        return _one_line(inner) or _one_line(_first_text(part, "text", "label")) or None
    if part.name in ("Chart", "Table"):
        return _table(part, depth, budget)
    if part.name == "Progress":
        return _progress(part)
    if part.name == "Connect":
        toolset = _one_line(_first_text(part, "toolset", "id"))
        return f"Sign in to {toolset} in the console: Toolsets > {toolset} > Connect" if toolset else None
    body = (
        _render(_dedent(part.inner), depth + 1, budget, numbered=part.name == "Steps")
        .strip("\n")
        .rstrip()
    )
    return _titled(_one_line(_first_text(part, *_TITLES.get(part.name, ()))), body)


def _titled(title: str, body: str) -> str:
    return "\n\n".join(
        piece for piece in (f"**{title}**" if title else "", body) if piece
    )


def _numbered(step: int, block: str) -> str:
    first, *rest = block.split("\n")
    return "\n".join(
        [f"{step}. {first}".rstrip(), *(f"   {line}" if line else "" for line in rest)]
    )


def _stat(part: Part) -> str | None:
    value = _one_line(_first_text(part, "value") or part.inner)
    if not value:
        return None
    label = _one_line(_first_text(part, "label", "title"))
    return f"{label}: {value}" if label else value


def _progress(part: Part) -> str | None:
    value = _number(part.props.get("value"))
    top = _number(part.props.get("max"))
    top = 100.0 if top is None else top
    if value is None or top <= 0:
        return None
    share = int(min(100.0, max(0.0, value / top * 100)) + 0.5)
    label = _one_line(_first_text(part, "label", "title"))
    return f"{label}: {share}%" if label else f"{share}%"


def _table(part: Part, depth: int, budget: Budget) -> str | None:
    """The rows of ``data`` (or ``rows``): a list of objects, or of lists with their ``columns``."""
    data = part.props.get("data")
    data = part.props.get("rows") if data is None else data
    if not isinstance(data, list) or not data:
        return None
    named = part.props.get("columns")
    if isinstance(named, list):
        columns = [_text(column) for column in named]
    else:
        columns = list(
            dict.fromkeys(key for row in data if isinstance(row, dict) for key in row)
        )
    if not columns or len(data) * len(columns) > _MAX_CELLS:
        return None
    lines = [_row(columns), _row(["---"] * len(columns))]
    for row in data:
        cells = (_text(_value_at(row, i, column)) for i, column in enumerate(columns))
        lines.append(_row([_render(cell, depth + 1, budget) for cell in cells]))
    return _titled(_one_line(_first_text(part, *_TITLES[part.name])), "\n".join(lines))


def _value_at(row: Any, index: int, column: str) -> Any:
    if isinstance(row, list):
        return row[index] if index < len(row) else None
    return row.get(column) if isinstance(row, dict) else None


def _row(cells: list[str]) -> str:
    return (
        "| "
        + " | ".join(" ".join(cell.splitlines()).replace("|", "\\|") for cell in cells)
        + " |"
    )


def _text(value: Any) -> str:
    """A value as the console writes it."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return (
            str(int(value)) if value.is_integer() and abs(value) < 1e21 else repr(value)
        )
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def _first_text(part: Part, *names: str) -> str:
    """The first of these attributes that says something."""
    return next((text for name in names if (text := _text(part.props.get(name)))), "")


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    if isinstance(value, str) and not _NUMBER_WORD.fullmatch(value):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _dedent(source: str) -> str:
    """Take away the indentation all lines after the first share: four spaces would make a code block."""
    first, *rest = source.split("\n")
    width = min(
        (len(line) - len(line.lstrip()) for line in rest if line.strip()), default=0
    )
    return "\n".join([first.lstrip(), *(line[width:] for line in rest)])


__all__ = ["plain_answer"]
