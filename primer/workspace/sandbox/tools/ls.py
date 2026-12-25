"""``ls`` for the sandbox backend."""

from __future__ import annotations

from typing import ClassVar

from pydantic import BaseModel

from primer.int.sandbox import FileStat, Sandbox
from primer.model.except_ import BadRequestError, NotFoundError
from primer.workspace.local.tools.ls import LsArgs
from primer.workspace.sandbox.tools._common import resolve_sandbox_path
from primer.workspace.tool import ToolCallContext, ToolResult, WorkspaceTool


# Caps a recursive walk (max_depth does not bound a wide tree); with no offset or limit, it also bounds the output.
_MAX_ENTRIES = 1_000


def _basename(path: str) -> str:
    # The real runtime returns absolute entry paths and a runtime may answer basenames: take the basename, or the root
    # is anchored twice.
    return path.rsplit("/", 1)[-1]


async def _walk(
    sandbox: Sandbox,
    root_abs: str,
    *,
    show_hidden: bool,
    recursive: bool,
    max_depth: int | None,
    max_entries: int,
) -> list[tuple[str, FileStat]]:
    """(path relative to root, FileStat) pairs; the cap stops the descent too, and hidden files are filtered at every
    level.
    """
    out: list[tuple[str, FileStat]] = []

    async def _visit(dir_abs: str, rel_prefix: str, depth: int) -> bool:
        for fs in await sandbox.list_dir(dir_abs):
            name = _basename(fs.path)
            if not show_hidden and name.startswith("."):
                continue
            if len(out) >= max_entries:
                return False
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            out.append((rel, fs))
            if recursive and fs.kind == "dir":
                if max_depth is None or depth + 1 < max_depth:
                    child_abs = f"{dir_abs}/{name}"
                    if not await _visit(child_abs, rel, depth + 1):
                        return False
        return True

    await _visit(root_abs, "", 0)
    return out


class SandboxLs(WorkspaceTool):
    """``ls``: list directory contents inside a sandbox."""

    read_only: ClassVar[bool] = True

    id: ClassVar[str] = "ls"
    # descriptions.py) - an agent sees the same guidance for the "ls"
    # tool id regardless of workspace backend.

    def __init__(self, sandbox: Sandbox, *, workspace_root: str) -> None:
        self._sandbox = sandbox
        self._root = workspace_root

    def parameters(self) -> type[BaseModel]:
        return LsArgs

    async def execute(
        self, args: BaseModel, ctx: ToolCallContext,
    ) -> ToolResult:
        del ctx
        assert isinstance(args, LsArgs)
        target = resolve_sandbox_path(self._root, args.path)
        info = await self._sandbox.stat(target)
        if info is None:
            raise NotFoundError(f"{args.path!r} not found")
        if info.kind != "dir":
            raise BadRequestError(f"{args.path!r} is not a directory")

        # Over-fetch by one, so a truncated walk is told from a tree of exactly the cap's size.
        results = await _walk(
            self._sandbox, target,
            show_hidden=args.show_hidden, recursive=args.recursive,
            max_depth=args.max_depth, max_entries=_MAX_ENTRIES + 1,
        )
        truncated = len(results) > _MAX_ENTRIES
        if truncated:
            results = results[:_MAX_ENTRIES]
        lines = []
        for rel, fs in results:
            mtime = fs.modified_at.strftime("%Y-%m-%dT%H:%M:%SZ")
            lines.append(
                f"{fs.kind:<7} {fs.size_bytes:>10} {mtime} {rel}"
            )
        if truncated:
            lines.append(
                f"... truncated at {_MAX_ENTRIES} entries (of unknown more)"
            )
        return ToolResult(output="\n".join(lines))


__all__ = ["SandboxLs"]
