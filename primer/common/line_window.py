"""Ranged reads: one text body's line window, with its pattern index.

Shared by ``system__get_document_content`` and the REST route it is curated over
(``GET /v1/collections/{id}/documents?path=``), so the tool and the route cannot drift.
``workspace__read`` does not use this: it serves numbered lines from a streaming, byte-capped
reader and matches its ``pattern`` in its own loop.

The pattern is the user's: it is checked and compiled through
:func:`primer.common.user_regex.compile_user_regex` (at most 1000 characters, the engine-parsed
repeat cap, never cached) and matched line by line under one :class:`MatchBudget` per call, the
way workspace ``grep`` does, so a catastrophic pattern ends in an error that names its cause
instead of stalling the call.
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
    """The body's line window, and its matching lines when a pattern is asked.

    ``offset`` is the 0-indexed first line (the ``workspace__read`` meaning) and ``limit`` the most
    lines to return (``None`` is no cap). With none of the three set the body comes back under
    ``text`` and nothing else, so an ordinary read is byte-identical to the unranged one. With
    any set, ``text`` holds the window's lines joined with ``"\\n"`` and the result adds
    ``total_lines``, ``start_line`` and ``end_line`` (1-indexed, inclusive, of the window) and
    ``truncated`` (true when lines exist after the window). With ``pattern``, ``text`` holds only
    the window's matching lines and the result adds ``matches`` (``[{"line", "text"}]``, the
    1-indexed body line and its text, at most :data:`RANGED_MATCH_CAP`; a cap that cut the list
    sets ``truncated``). The pattern is compiled through :func:`compile_user_regex` (a refusal or
    an invalid pattern raises :class:`~primer.common.user_regex.UserRegexError`) and each window
    line is matched under ONE :class:`MatchBudget` for the call (a match past its bound raises
    :class:`~primer.common.user_regex.UserRegexTimeout`); the caller answers both as a bad
    request naming the problem.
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
