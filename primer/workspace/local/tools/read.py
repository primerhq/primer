"""``read``: a file with offset/limit pagination and an optional pattern filter.

The user's ``pattern`` is compiled through :mod:`primer.common.user_regex` and matched under one time budget per call,
so a catastrophic pattern is a bad request, not a stall.
"""

from __future__ import annotations

import asyncio
import io
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from pydantic import BaseModel, Field

from primer.common.line_window import RANGED_MATCH_SECONDS, RANGED_PER_SEARCH_SECONDS
from primer.common.user_regex import (
    MatchBudget,
    UserRegexError,
    UserRegexTimeout,
    compile_user_regex,
)
from primer.model.except_ import BadRequestError, NotFoundError
from primer.workspace.tool import ToolCallContext, ToolResult, WorkspaceTool
from primer.workspace.local import rooted
from primer.workspace.local.tools._common import (
    TOOL_RESULT_CAP_BYTES,
    resolve_workspace_path,
)

if TYPE_CHECKING:
    import regex


_BINARY_SNIFF_BYTES = 1024
_DEFAULT_LIMIT = 2000
#: Character bound per ``readline`` call: one call decodes at most this
#: many characters, so a single call's memory is bounded.
_LINE_READ_CHARS = TOOL_RESULT_CAP_BYTES


class ReadArgs(BaseModel):
    """Arguments for the ``read`` tool."""

    path: str = Field(..., description="File path relative to the workspace root.")
    offset: int = Field(
        default=0,
        ge=0,
        description="Line number to start from (0-indexed).",
    )
    limit: int | None = Field(
        default=_DEFAULT_LIMIT,
        ge=1,
        description="Max lines to return. Pass null for no cap.",
    )
    pattern: str | None = Field(
        default=None,
        description=(
            "Regular expression (at most 1000 characters): only the "
            "window's lines that match it are returned, still numbered. "
            "An invalid or over-budget pattern is a bad request."
        ),
    )


class Read(WorkspaceTool):
    """Read a file with offset/limit pagination, lines numbered ``%6d→%s``; binary files (NUL sniff) give a summary
    string.

    The file is streamed in text mode (universal newlines, invalid bytes replaced; unlike ``str.splitlines()`` no split
    on ``\\x0c`` or ``\\u2028``) and cut at ``TOOL_RESULT_CAP_BYTES`` ENCODED bytes, so memory and result are bounded.
    ``truncated`` is True whenever less than the whole file is returned, so the outer truncation is skipped.
    """

    read_only: ClassVar[bool] = True
    self_bounded: ClassVar[bool] = True

    id: ClassVar[str] = "read"

    def __init__(self, workspace_root: Path) -> None:
        self._root = Path(workspace_root)

    def parameters(self) -> type[BaseModel]:
        return ReadArgs

    async def execute(self, args: BaseModel, ctx: ToolCallContext) -> ToolResult:
        assert isinstance(args, ReadArgs)
        target = resolve_workspace_path(self._root, args.path)
        try:
            found = await asyncio.to_thread(rooted.lstat, self._root, target)
            if found is None:
                raise NotFoundError(f"{args.path!r} not found")
            if not stat.S_ISREG(found.st_mode):
                raise BadRequestError(f"{args.path!r} is not a file")
            # Binary sniff first: avoid loading a 2 GB binary into memory.
            sample, size = await asyncio.to_thread(_read_head_bytes, self._root, target, _BINARY_SNIFF_BYTES)
        except rooted.Refused as exc:
            raise BadRequestError(f"{args.path!r} goes through a link") from exc
        if _looks_binary(sample):
            ctx.session.mark_read(args.path)
            return ToolResult(
                output=f"<binary file: {size} bytes>",
                truncated=True,
            )

        # The user's pattern is compiled before any read and matched under one time budget per call, as grep does.
        rx = None
        if args.pattern is not None:
            try:
                rx = compile_user_regex(args.pattern, what="read pattern")
            except UserRegexError as exc:
                raise BadRequestError(str(exc)) from None
        budget = (
            MatchBudget(
                RANGED_MATCH_SECONDS,
                per_search=RANGED_PER_SEARCH_SECONDS,
                what="read pattern",
            )
            if rx is not None
            else None
        )
        try:
            lines, cut, had_more, line_cut, dropped = await asyncio.to_thread(
                _read_window, self._root, target, args.offset, args.limit, rx, budget
            )
        except UserRegexTimeout as exc:
            raise BadRequestError(str(exc)) from exc
        except rooted.Refused as exc:
            raise BadRequestError(f"{args.path!r} goes through a link") from exc
        formatted = "\n".join(lines)
        ctx.session.mark_read(args.path)

        truncated = cut or args.offset > 0 or had_more or (rx is not None and dropped)
        if cut:
            output = formatted + (
                f"\n[window cut at {TOOL_RESULT_CAP_BYTES} bytes: "
                f"{len(lines)} lines shown]"
            )
            if line_cut:
                output += (
                    f"\n[last line cut: it is longer than "
                    f"{TOOL_RESULT_CAP_BYTES} bytes; only its head is shown]"
                )
        else:
            output = formatted
        return ToolResult(output=output, truncated=truncated)


def _read_head_bytes(root: Path, path: Path, n: int) -> tuple[bytes, int]:
    """The first ``n`` bytes of the file and its size."""
    with rooted.open_read(root, path) as fh:
        return fh.read(n), os.fstat(fh.fileno()).st_size


def _read_window(
    root: Path,
    path: Path,
    offset: int,
    limit: int | None,
    rx: "regex.Pattern | None" = None,
    budget: MatchBudget | None = None,
) -> tuple[list[str], bool, bool, bool, bool]:
    """The ``[offset, offset+limit)`` line window in text mode, memory and result bounded by ``TOOL_RESULT_CAP_BYTES``.

    With ``rx`` only matching lines are served (their numbers kept). Returns ``(lines, cut, had_more, line_cut,
    dropped)``: ``cut`` by the byte cap, ``had_more`` past the window, ``line_cut`` last line cut at its head,
    ``dropped`` by the pattern.
    """
    formatted_lines: list[str] = []
    size = 0
    cut = False
    had_more = False
    line_cut = False
    dropped = False
    window_lines = 0
    idx = -1
    with io.TextIOWrapper(rooted.open_read(root, path), encoding="utf-8", errors="replace", newline=None) as fh:
        while True:
            piece = fh.readline(_LINE_READ_CHARS)
            if not piece:
                break  # EOF: a final line, if any, was already read
            idx += 1
            if not piece.endswith("\n"):
                if idx < offset:
                    # A skipped line keeps nothing: consume it to its end
                    # (or EOF) in bounded reads, one piece at a time.
                    while True:
                        nxt = fh.readline(_LINE_READ_CHARS)
                        if not nxt or nxt.endswith("\n"):
                            break
                else:
                    # A window line: accumulate to its newline, stopping once its ENCODED head outruns the cap.
                    enc = len(piece.encode("utf-8"))
                    while enc <= TOOL_RESULT_CAP_BYTES and not piece.endswith("\n"):
                        nxt = fh.readline(_LINE_READ_CHARS)
                        if not nxt:
                            break
                        piece += nxt
                        enc += len(nxt.encode("utf-8"))
            if idx < offset:
                continue
            if limit is not None and window_lines >= limit:
                # A line exists past the window: the pagination flag,
                # decided from the line itself, not assumed.
                had_more = True
                break
            window_lines += 1
            line = piece[:-1] if piece.endswith("\n") else piece
            if rx is not None:
                # Past the search budget this raises UserRegexTimeout, which the caller answers as a bad request.
                if budget.search(rx, line) is None:
                    dropped = True
                    continue
            numbered = f"{idx + 1:>6}\u2192{line}"
            room = TOOL_RESULT_CAP_BYTES - size - (1 if formatted_lines else 0)
            numbered_size = len(numbered.encode("utf-8"))
            if numbered_size <= room:
                if formatted_lines:
                    size += 1  # the "\n" that joins this line
                formatted_lines.append(numbered)
                size += numbered_size
            else:
                # The line would pass the cap: show what fits the remaining room (on a character boundary), named as
                # cut, and stop.
                part = _cut_encoded(numbered, room)
                if part:
                    formatted_lines.append(part)
                    line_cut = len(line.encode("utf-8")) > TOOL_RESULT_CAP_BYTES
                cut = True
                had_more = True
                break
    return formatted_lines, cut, had_more, line_cut, dropped


def _cut_encoded(s: str, budget: int) -> str:
    """The longest character prefix of ``s`` of at most ``budget`` UTF-8 bytes (never splits a character)."""
    if budget <= 0:
        return ""
    if len(s.encode("utf-8")) <= budget:
        return s
    lo, hi = 0, len(s)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(s[:mid].encode("utf-8")) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return s[:lo]


def _looks_binary(sample: bytes) -> bool:
    """Heuristic: NUL byte in the first chunk = binary."""
    return b"\x00" in sample


__all__ = ["Read", "ReadArgs"]
