"""Heading anchors for wiki pages.

A page's body opens with ``# <title>`` (the build renders it from the
frontmatter), so that heading is an anchor like any other. Fenced code blocks
never contribute headings: a runbook shows tool calls and JSON, and a ``#``
line inside a sample is a comment, not a heading.
"""
from __future__ import annotations

import re

__all__ = ["heading_anchor", "page_anchors"]

_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")


def heading_anchor(text: str) -> str:
    """The ``#anchor`` form of a heading title.

    Lowercased; every run of characters outside ``[a-z0-9]`` becomes one
    ``-``; ``-`` is stripped at both ends; a title that reduces to nothing is
    ``section``.
    """
    return _NON_ALNUM.sub("-", text.lower()).strip("-") or "section"


def page_anchors(body: str) -> list[tuple[str, int, int]]:
    """``(anchor, level, line_index)`` for every markdown heading of ``body``, in order.

    ``line_index`` counts from the body's first line, 0-indexed. A repeated
    anchor takes the suffix ``-1``, ``-2``, ... in order of appearance, so
    every anchor is unique within the page. The fence handling is the one
    ``wiki_links`` uses in the build.
    """
    out: list[tuple[str, int, int]] = []
    seen: dict[str, int] = {}
    fence: tuple[str, int] | None = None
    for index, line in enumerate(body.split("\n")):
        opening = _FENCE.match(line)
        if fence is not None:
            stripped = line.strip()
            if opening and stripped[0] == fence[0] and len(stripped) >= fence[1] and set(stripped) == {fence[0]}:
                fence = None
            continue
        if opening:
            fence = (opening.group(1)[0], len(opening.group(1)))
            continue
        match = _HEADING.match(line)
        if match is None:
            continue
        base = heading_anchor(match.group(2))
        count = seen.get(base, 0)
        seen[base] = count + 1
        out.append((base if count == 0 else f"{base}-{count}", len(match.group(1)), index))
    return out
