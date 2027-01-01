"""Sandbox ABC: the execution and filesystem interface of non-local workspace backends; ``SandboxWorkspace`` wraps one
as a ``Workspace``.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class OutputTooLargeError(Exception):
    """A command was stopped because it wrote more than its reader holds."""


class ExecResult(BaseModel):
    """Result of one :meth:`Sandbox.exec` call."""

    exit_code: int = Field(..., description="Process exit code (-1 if killed).")
    stdout: str = Field(default="", description="UTF-8 decoded stdout.")
    stderr: str = Field(default="", description="UTF-8 decoded stderr.")
    duration_seconds: float = Field(
        default=0.0, description="Wall time the exec took.",
    )


class FileStat(BaseModel):
    """One filesystem entry's metadata."""

    path: str = Field(..., min_length=1)
    kind: Literal["file", "dir", "symlink"]
    size_bytes: int = Field(..., ge=0)
    mode: int = Field(..., description="POSIX mode bits.")
    modified_at: datetime


class SandboxInspectInfo(BaseModel):
    """Sandbox runtime status snapshot."""

    state: Literal[
        "created", "running", "stopped", "exited", "failed", "unknown"
    ]
    started_at: datetime | None = None
    finished_at: datetime | None = None
    exit_code: int | None = None
    detail: dict[str, Any] = Field(default_factory=dict)


class Sandbox(ABC):
    """One materialised execution environment (container or pod)."""

    @property
    @abstractmethod
    def id(self) -> str:
        """Stable identifier scoped to the backing runtime."""

    @abstractmethod
    async def exec(
        self,
        command: str | list[str],
        *,
        workdir: str = "/workspace",
        env: dict[str, str] | None = None,
        timeout_seconds: float | None = None,
        stdin: bytes | None = None,
        abort: asyncio.Event | None = None,
        access: str = "write",
        writes: list[str] | None = None,
    ) -> ExecResult:
        """Run a command (a string via ``sh -c``); on timeout kill it and raise ``TimeoutError``; ``abort`` cancels
        cooperatively.

        ``access="write"`` (default) serialises against other writers of ``workdir`` (or only ``writes``); ``"read"``
        stays parallel.
        """

    async def converse(
        self,
        command: list[str],
        *,
        first: bytes,
        answer: Callable[[bytes], Awaitable[bytes]],
        timeout_seconds: float,
        env: dict[str, str] | None = None,
    ) -> ExecResult | None:
        """Run a command that talks: ``first`` is its first input, and what ``answer`` makes of each line it writes is the
        next. ``stdout`` is what it wrote after the last line. ``None``, and nothing ran, where this is not possible.

        ``timeout_seconds`` does not count the time in ``answer``; past it the command is killed (``TimeoutError``). A
        line without an end raises ``OutputTooLargeError``. It takes no write lock.
        """
        return None

    @abstractmethod
    async def read_file(self, path: str) -> bytes: ...

    async def read_file_from(self, path: str, offset: int) -> bytes:
        """The file's bytes from byte ``offset`` (empty at or past the end). The default reads the whole file; a sandbox that can seek overrides it."""
        return (await self.read_file(path))[offset:]

    @abstractmethod
    async def write_file(
        self, path: str, content: bytes, *, mode: int | None = None,
    ) -> None: ...

    async def append_file(self, path: str, content: bytes) -> None:
        """Append ``content``, creating the file and parents; each call must land as one contiguous chunk.

        The default read-modify-write is not safe under concurrent writers: override it with an atomic append.
        """
        existing: bytes
        try:
            existing = await self.read_file(path)
        except (FileNotFoundError, OSError):
            existing = b""
        await self.write_file(path, existing + content)

    async def append_line(self, path: str, line: bytes) -> int:
        """Append ``line`` plus a newline and return its byte offset; concurrent calls must never interleave.

        Backends with a native atomic append MUST override; the default goes through :meth:`append_file`.
        """
        try:
            existing = await self.read_file(path)
        except (FileNotFoundError, OSError):
            existing = b""
        offset = len(existing)
        await self.write_file(path, existing + line + b"\n")
        return offset

    async def make_dir(self, path: str) -> None:
        """``mkdir -p`` (via :meth:`exec` by default), raising ``OSError`` on failure so the workspace layer maps a
        clean 4xx.
        """
        result = await self.exec(["mkdir", "-p", path])
        if result.exit_code != 0:
            raise OSError(result.stderr.strip() or f"mkdir -p {path!r} failed")

    @abstractmethod
    async def list_dir(self, path: str) -> list[FileStat]: ...

    @abstractmethod
    async def stat(self, path: str) -> FileStat | None: ...

    @abstractmethod
    async def delete(self, path: str) -> None: ...

    @abstractmethod
    def archive(self, paths: list[str]) -> AsyncIterator[bytes]:
        """Stream a tar archive. Async generator; iterate with
        ``async for``."""

    @abstractmethod
    async def inspect(self) -> SandboxInspectInfo: ...

    @abstractmethod
    async def stop(self) -> None:
        """Stop the container or pod; the handle stays usable and ``WorkspaceBackend.get()`` restarts it."""

    @abstractmethod
    async def remove(self) -> None:
        """Permanently remove the container/pod AND its volumes."""


__all__ = [
    "ExecResult",
    "FileStat",
    "Sandbox",
    "SandboxInspectInfo",
]
