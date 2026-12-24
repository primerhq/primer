"""A line window of a text body with its pattern matches, shared by the document tool and route so they agree.

The user's pattern goes through :mod:`primer.common.user_regex`, under one budget per call. ``workspace__read`` has its
own reader.
"""

from __future__ import annotations

from typing import Any

from primer.common.user_regex import MatchBudget, compile_user_regex

#: The total time one ranged read's pattern may spend, over every line of the window.
RANGED_MATCH_SECONDS = 10.0
#: The bound of one line's match.
RANGED_PER_SEARCH_SECONDS = 2.0
#: The cap on the matches list a pattern adds.
RANGED_MATCH_CAP = 500


def _split_lines(text: str) -> list[str]:
    """The text's lines on universal newlines (``\\n``, ``\\r\\n``, a lone ``\\r``)."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]  # a trailing newline ends the last line; it is not an empty line
    return lines


def ranged_read(
    text: str,
    *,
    offset: int = 0,
    limit: int | None = None,
    pattern: str | None = None,
) -> dict[str, Any]:
    """The body's lines from ``offset`` (0-based), at most ``limit``, and those matching ``pattern``.

    With none of the three set, only ``text``, unchanged. Else also ``total_lines``, ``start_line``, ``end_line`` (1-based,
    inclusive) and ``truncated``; a pattern adds ``matches`` (at most :data:`RANGED_MATCH_CAP`) and keeps only matching
    lines in ``text``. A bad or too slow pattern raises ``UserRegexError`` or ``UserRegexTimeout``.
    """
    if offset == 0 and limit is None and pattern is None:
        return {"text": text}
    lines = _split_lines(text)
    total = len(lines)
    end = total if limit is None else min(total, offset + limit)
    window = lines[offset:end]
    result: dict[str, Any] = {
        "text": "\n".join(window),
        "total_lines": total,
        "start_line": offset + 1,
        "end_line": offset + len(window),
        "truncated": end < total,
    }
    if pattern is not None:
        compiled = compile_user_regex(pattern, what="pattern", stored=False)
        budget = MatchBudget(RANGED_MATCH_SECONDS, per_search=RANGED_PER_SEARCH_SECONDS, what="pattern")
        matches: list[dict[str, Any]] = []
        for index, line in enumerate(window):
            if budget.search(compiled, line) is not None:
                matches.append({"line": offset + index + 1, "text": line})
                if len(matches) >= RANGED_MATCH_CAP:
                    result["truncated"] = True
                    break
        result["matches"] = matches
        result["text"] = "\n".join(m["text"] for m in matches)
    return result


__all__ = [
    "RANGED_MATCH_CAP",
    "RANGED_MATCH_SECONDS",
    "RANGED_PER_SEARCH_SECONDS",
    "ranged_read",
]
