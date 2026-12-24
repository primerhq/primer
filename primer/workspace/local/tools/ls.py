"""``ls`` -- list directory contents inside a workspace."""

from __future__ import annotations

import asyncio
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import ClassVar

from pydantic import BaseModel, Field

from primer.model.except_ import BadRequestError, NotFoundError
from primer.workspace.tool import ToolCallContext, ToolResult, WorkspaceTool
from primer.workspace.local import rooted
from primer.workspace.local.tools._common import resolve_workspace_path


# Caps a recursive walk (max_depth does not bound a wide tree); with no offset or limit, it also bounds the output.
_MAX_ENTRIES = 1_000


class LsArgs(BaseModel):
    """Arguments for the ``ls`` tool."""

    path: str = Field(
        default=".",
        description="Directory path relative to the workspace root.",
    )
    show_hidden: bool = Field(
        default=False,
        description="Include dotfiles in the listing.",
    )
    recursive: bool = Field(
        default=False,
        description="Walk subdirectories.",
    )
    max_depth: int | None = Field(
        default=None,
        description="Maximum recursion depth when ``recursive`` is True.",
        ge=1,
    )


class Ls(WorkspaceTool):
    """List a folder, one ``<type> <size> <mtime> <name>`` line per entry (``f``/``d``/``l``), sorted by name.

    Folders and links report size 0; mtime is UTC ISO-8601, as the sandbox backend renders it.
    """

    read_only: ClassVar[bool] = True

    id: ClassVar[str] = "ls"
    # descriptions.py) - an agent sees the same guidance for the "ls"
    # tool id regardless of workspace backend.

    def __init__(self, workspace_root: Path) -> None:
        self._root = Path(workspace_root)

    def parameters(self) -> type[BaseModel]:
        return LsArgs

    async def execute(self, args: BaseModel, ctx: ToolCallContext) -> ToolResult:
        del ctx
        assert isinstance(args, LsArgs)
        target = resolve_workspace_path(self._root, args.path)
        try:
            found = await asyncio.to_thread(rooted.lstat, self._root, target)
        except rooted.Refused as exc:
            raise BadRequestError(f"{args.path!r} goes through a link") from exc
        if found is None:
            raise NotFoundError(f"{args.path!r} not found")
        if not stat.S_ISDIR(found.st_mode):
            raise BadRequestError(f"{args.path!r} is not a directory")

        # Over-fetch by one, so a truncated walk is told from a tree of exactly the cap's size.
        try:
            entries = await asyncio.to_thread(
                _walk,
                self._root,
                target,
                show_hidden=args.show_hidden,
                recursive=args.recursive,
                max_depth=args.max_depth,
                max_entries=_MAX_ENTRIES + 1,
            )
        except PermissionError as exc:
            raise BadRequestError(f"cannot list {args.path!r}: Permission denied") from exc
        truncated = len(entries) > _MAX_ENTRIES
        if truncated:
            entries = entries[:_MAX_ENTRIES]
        lines = [_format_entry(entry, info, target) for entry, info in entries]
        if truncated:
            lines.append(
                f"... truncated at {_MAX_ENTRIES} entries (of unknown more)"
            )
        return ToolResult(output="\n".join(lines))


def _walk(
    workspace_root: Path,
    root: Path,
    *,
    show_hidden: bool,
    recursive: bool,
    max_depth: int | None,
    max_entries: int,
) -> list[tuple[Path, os.stat_result]]:
    """The entries under ``root`` with their own stat: a link is listed, never entered."""
    out: list[tuple[Path, os.stat_result]] = []

    def _visit(directory: Path, depth: int) -> bool:
        """False once max_entries is reached: the caller stops appending and descending."""
        try:
            children = sorted(rooted.listdir(workspace_root, directory), key=lambda c: c[0].lower())
        except PermissionError:
            if depth == 0:
                raise  # the folder that was asked for: execute says so
            return True
        except OSError:   # gone, or swapped for a link: it lists nothing
            return True
        for name, info in children:
            if not show_hidden and name.startswith("."):
                continue
            if len(out) >= max_entries:
                return False
            child = directory / name
            out.append((child, info))
            if recursive and stat.S_ISDIR(info.st_mode):
                if max_depth is None or depth + 1 < max_depth:
                    if not _visit(child, depth + 1):
                        return False
        return True

    _visit(root, 0)
    return out


def _format_entry(entry: Path, info: os.stat_result, base: Path) -> str:
    kind, size = "f", info.st_size
    if stat.S_ISLNK(info.st_mode):
        kind, size = "l", 0
    elif stat.S_ISDIR(info.st_mode):
        kind, size = "d", 0
    mtime = datetime.fromtimestamp(info.st_mtime, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    rel = entry.relative_to(base).as_posix()
    return f"{kind} {size:>10} {mtime} {rel}"


__all__ = ["Ls", "LsArgs"]
