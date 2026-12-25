"""``read`` for the sandbox backend: any line window of any file, with bounded memory and result, like the local
``read``.

The file is paged through ``read_file_range`` (a sandbox without it gets the whole-file read), so a big file cannot drop
the connection. Lines break on ``\\n``, ``\\r\\n`` and a lone ``\\r``; output is capped at ``TOOL_RESULT_CAP_BYTES``
encoded bytes, and ``pattern`` keeps only the window's matching lines.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from pydantic import BaseModel

from primer.common.line_window import RANGED_MATCH_SECONDS, RANGED_PER_SEARCH_SECONDS
from primer.common.user_regex import (
    MatchBudget,
    UserRegexError,
    UserRegexTimeout,
    compile_user_regex,
)
from primer.int.sandbox import Sandbox
from primer.model.except_ import BadRequestError, NotFoundError
from primer.workspace.local.tools.read import (
    ReadArgs,
    _cut_encoded,
)
from primer.workspace.local.tools._common import TOOL_RESULT_CAP_BYTES
from primer.workspace.sandbox.tools._common import resolve_sandbox_path
from primer.workspace.tool import ToolCallContext, ToolResult, WorkspaceTool

if TYPE_CHECKING:
    import regex


_BINARY_SNIFF_BYTES = 1024
#: Bytes fetched per round-trip of the window read (a base64 frame of this
#: size is a fraction of the 256 MiB WebSocket frame cap).
_CHUNK_BYTES = 128 * 1024
#: Most bytes one UNFINISHED line may hold: a skipped line past it is discarded, a window line past it is served cut.
_PENDING_MAX = TOOL_RESULT_CAP_BYTES


def _compile_pattern(
    args: ReadArgs,
) -> "tuple[regex.Pattern | None, MatchBudget | None]":
    """The user's pattern, checked and compiled as the local read does (refusal: bad request), with one match budget per
    call.
    """
    if args.pattern is None:
        return None, None
    try:
        rx = compile_user_regex(args.pattern, what="read pattern")
    except UserRegexError as exc:
        raise BadRequestError(str(exc)) from None
    return rx, MatchBudget(
        RANGED_MATCH_SECONDS, per_search=RANGED_PER_SEARCH_SECONDS, what="read pattern"
    )


class SandboxRead(WorkspaceTool):
    """Read a file with offset+limit pagination via Sandbox."""

    read_only: ClassVar[bool] = True
    self_bounded: ClassVar[bool] = True  # the window read cuts at TOOL_RESULT_CAP_BYTES itself

    id: ClassVar[str] = "read"

    def __init__(self, sandbox: Sandbox, *, workspace_root: str) -> None:
        self._sandbox = sandbox
        self._root = workspace_root

    def parameters(self) -> type[BaseModel]:
        return ReadArgs

    async def execute(
        self, args: BaseModel, ctx: ToolCallContext,
    ) -> ToolResult:
        assert isinstance(args, ReadArgs)
        target = resolve_sandbox_path(self._root, args.path)
        info = await self._sandbox.stat(target)
        if info is None:
            raise NotFoundError(f"{args.path!r} not found")
        if info.kind != "file":
            raise BadRequestError(f"{args.path!r} is not a file")

        range_read = getattr(self._sandbox, "read_file_range", None)
        if getattr(self._sandbox, "supports_range_read", True) is False:
            # A runtime below protocol 1.8 ignores the byte limit and sends the whole file, so read it once.
            range_read = None
        if range_read is None:
            # Legacy Sandbox impl, or a runtime without a bounded read: the
            # old whole-file path (kept so such a sandbox keeps working).
            return await self._read_whole_file(target, args, ctx)

        sniff = await range_read(target, 0, _BINARY_SNIFF_BYTES)
        if b"\x00" in sniff:
            ctx.session.mark_read(args.path)
            return ToolResult(
                output=f"<binary file: {info.size_bytes} bytes>",
                truncated=True,
            )

        # The user's pattern is compiled after the binary sniff and matched on the window lines under one time budget.
        rx, budget = _compile_pattern(args)
        try:
            lines, cut, had_more, line_cut, dropped = await self._read_window(
                range_read, target, info.size_bytes, args.offset, args.limit,
                rx, budget,
            )
        except UserRegexTimeout as exc:
            raise BadRequestError(str(exc)) from exc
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

    async def _read_whole_file(
        self, target: str, args: ReadArgs, ctx: ToolCallContext
    ) -> ToolResult:
        """The legacy whole-file read (a sandbox without read_file_range)."""
        body = await self._sandbox.read_file(target)
        if b"\x00" in body[:_BINARY_SNIFF_BYTES]:
            ctx.session.mark_read(args.path)
            return ToolResult(
                output=f"<binary file: {len(body)} bytes>",
                truncated=True,
            )

        text = body.decode("utf-8", errors="replace")
        lines = text.splitlines()
        end = (
            args.offset + args.limit if args.limit is not None
            else len(lines)
        )
        sliced = lines[args.offset:end]
        rx, budget = _compile_pattern(args)
        try:
            kept: list[tuple[int, str]] = []
            dropped = False
            for i, line in enumerate(sliced):
                if rx is not None and budget.search(rx, line) is None:
                    dropped = True
                    continue
                kept.append((args.offset + i + 1, line))
        except UserRegexTimeout as exc:
            raise BadRequestError(str(exc)) from exc
        formatted = "\n".join(
            f"{no:>6}\u2192{line}" for no, line in kept
        )
        ctx.session.mark_read(args.path)
        truncated = (
            args.offset > 0 or end < len(lines) or (rx is not None and dropped)
        )
        # The tool bounds its own result (self_bounded): cut the window at the cap, as the paged read does.
        if len(formatted.encode("utf-8")) > TOOL_RESULT_CAP_BYTES:
            formatted = _cut_encoded(formatted, TOOL_RESULT_CAP_BYTES)
            shown = formatted.count("\n") + 1
            formatted += f"\n[window cut at {TOOL_RESULT_CAP_BYTES} bytes: {shown} lines shown]"
            truncated = True
        return ToolResult(output=formatted, truncated=truncated)

    async def _read_window(
        self,
        range_read,
        target: str,
        size: int,
        offset: int,
        limit: int | None,
        rx: "regex.Pattern | None",
        budget: MatchBudget | None,
    ) -> tuple[list[str], bool, bool, bool, bool]:
        """The ``[offset, offset + limit)`` line window of *target*, read in ``_CHUNK_BYTES`` steps.

        Line breaks are text mode's (``\\n``, ``\\r\\n``, lone ``\\r``), not ``str.splitlines()``'s, so numbers match
        the local read; with *rx* only matching lines are kept (their numbers stay). Returns ``(lines, cut, had_more,
        line_cut, dropped)``.
        """
        kept: list[str] = []
        size_acc = 0  # encoded bytes of the formatted output so far
        cut = False
        had_more = False
        line_cut = False
        dropped = False
        line_no = 0  # completed lines so far (0-indexed)
        pending = b""  # the current unfinished line's retained head
        stop = False
        pos = 0

        def handle_line(line_bytes: bytes) -> None:
            """One completed line (its full content); advances the window."""
            nonlocal line_no, cut, had_more, line_cut, size_acc, stop, dropped
            text = line_bytes.decode("utf-8", errors="replace")
            if line_no < offset:
                line_no += 1
                return
            if limit is not None and (line_no - offset) >= limit:
                had_more = True
                stop = True
                return
            if rx is not None and budget.search(rx, text) is None:
                # A line the pattern leaves out keeps its number and marks the window as not fully served.
                dropped = True
                line_no += 1
                return
            numbered = f"{line_no + 1:>6}\u2192{text}"
            room = TOOL_RESULT_CAP_BYTES - size_acc - (1 if kept else 0)
            numbered_size = len(numbered.encode("utf-8"))
            if numbered_size <= room:
                if kept:
                    size_acc += 1  # the "\n" that joins this line
                kept.append(numbered)
                size_acc += numbered_size
            else:
                part = _cut_encoded(numbered, room)
                if part:
                    kept.append(part)
                line_cut = len(text.encode("utf-8")) > TOOL_RESULT_CAP_BYTES
                cut = True
                had_more = True
                stop = True
            line_no += 1

        def serve_head_and_stop(head: bytes) -> None:
            """A window line past the pending bound is over the cap: serve its head and stop, as the local read does."""
            nonlocal line_no, cut, had_more, line_cut, size_acc, stop, dropped
            text = head.decode("utf-8", errors="replace").rstrip("\r")
            if rx is not None and budget.search(rx, text) is None:
                # The pattern leaves this over-cap line out: not served, and
                # the window stops at the cap exactly as if it had been.
                dropped = True
                had_more = True
                stop = True
                line_no += 1
                return
            numbered = f"{line_no + 1:>6}\u2192{text}"
            room = TOOL_RESULT_CAP_BYTES - size_acc - (1 if kept else 0)
            part = _cut_encoded(numbered, room)
            if part:
                kept.append(part)
            line_cut = True
            cut = True
            had_more = True
            stop = True
            line_no += 1

        while not stop:
            if pos >= size:
                break
            chunk = await range_read(target, pos, min(_CHUNK_BYTES, size - pos))
            pos += len(chunk)
            if not chunk:
                # The file shrank after the stat: an unfinished line is the last; a lone deferred \r is the break of a
                # counted line.
                if pending and pending != b"\r":
                    handle_line(pending)
                break
            if pending == b"\r":
                # A deferred lone \r is the break of a counted line: a following \n is the other half of the CRLF, so
                # consume it.
                if chunk.startswith(b"\n"):
                    chunk = chunk[1:]
                pending = b""
                if not chunk:
                    if pos >= size:
                        # The file ended on the pair (the only remaining byte was the \n): nothing follows the counted line.
                        break
                    # The whole chunk was the pair's second half: fetch the next one.
                    continue
            data = pending + chunk
            eof = pos >= size

            # Settle every complete line in *data*; the tail (an unfinished
            # line, possibly an ambiguous trailing lone \r) carries on.
            if eof:
                found = True
                settled, pending = data, b""
                ends_with_break = data.endswith((b"\n", b"\r"))
            else:
                found = False
                j = len(data) - 1
                while j >= 0:
                    c = data[j]
                    if c == 0x0A:  # \n
                        cut_at, found = j + 1, True
                        break
                    if c == 0x0D:  # \r
                        if j + 1 < len(data) and data[j + 1] == 0x0A:
                            cut_at, found = j + 2, True  # a complete \r\n
                        elif j + 1 < len(data):
                            cut_at, found = j + 1, True  # a lone \r: a line break
                        else:
                            cut_at, found = j, True  # a trailing lone \r: may be half of a \r\n, defer it
                        break
                    j -= 1
                if not found:
                    settled, pending, ends_with_break = b"", data, False
                else:
                    settled, pending = data[:cut_at], data[cut_at:]
                    # A deferred trailing lone \r ends the line BEFORE it, so the last settled segment is that line, not
                    # a new one.
                    ends_with_break = pending != b"\r"

            # Bound the unfinished line: past _PENDING_MAX it is served cut (in the window) or discarded until its
            # break.
            in_window = line_no >= offset and (limit is None or line_no < offset + limit)
            if pending and len(pending) > _PENDING_MAX and not eof:
                if in_window:
                    serve_head_and_stop(pending[:_PENDING_MAX])
                    stop = True
                    break
                pending = b""

            if found:
                # \n, \r\n and a lone \r all break lines; a \r\n in the settled part is complete. An empty settled part
                # still counts.
                parts = settled.replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n")
                if ends_with_break:
                    parts.pop()  # the empty tail after the final break
                for line_bytes in parts:
                    handle_line(line_bytes)
                    if stop:
                        break
        # had_more is True only when a line exists past the returned window, as the local read does.
        return kept, cut, had_more, line_cut, dropped


__all__ = ["SandboxRead"]
