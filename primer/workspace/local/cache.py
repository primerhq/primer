"""Per-session cache of oversized tool output under the workspace's ``.tmp/``: the full text goes to a file and the
model gets a preview and the path to read back.
"""

from __future__ import annotations

import asyncio
import logging
import re
import stat
import time
from datetime import timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from primer.workspace.local import rooted


logger = logging.getLogger(__name__)


_DEFAULT_MAX_LINES = 2000
_DEFAULT_MAX_BYTES = 50 * 1024
_DEFAULT_RETENTION = timedelta(days=7)
_BACKGROUND_INTERVAL_SECONDS = 60 * 60  # one hour

# Filename shape: tool_<nanos>_<counter>.txt. Sortable, monotonic within a
# process, and decodable for retention sweeps.
_FILENAME_PATTERN = re.compile(r"^tool_(\d+)_(\d+)\.txt$")


class TruncatedOutput(BaseModel):
    """The result of running text through :meth:`LocalTruncationStore.output`."""

    content: str = Field(
        ...,
        description=(
            "What the LLM should see. Either the original text (when "
            "under the limits) or a preview followed by a hint pointing "
            "at the cached full output."
        ),
    )
    truncated: bool = Field(
        ...,
        description="True iff the original text was over the limits and was cached.",
    )
    output_path: str | None = Field(
        default=None,
        description=(
            "Absolute path to the cached full output when ``truncated`` "
            "is True. ``None`` when the original text fit under the limits."
        ),
    )


class LocalTruncationStore:
    """The workspace's ``.tmp/`` store, one folder per session.

    Files are ``tool_<nanos>_<counter>.txt``; the retention sweep reads the age from the name, not from ``stat()``.
    """

    def __init__(
        self,
        root: Path,
        *,
        max_lines: int = _DEFAULT_MAX_LINES,
        max_bytes: int = _DEFAULT_MAX_BYTES,
        retention: timedelta = _DEFAULT_RETENTION,
        workspace_root: Path | None = None,
    ) -> None:
        if max_lines < 1:
            raise ValueError("max_lines must be >= 1")
        if max_bytes < 1:
            raise ValueError("max_bytes must be >= 1")
        if retention.total_seconds() <= 0:
            raise ValueError("retention must be positive")

        self._root = Path(root)
        #: File operations below ``.tmp/`` start at the workspace root, so no link on the way down is followed.
        self._workspace_root = Path(workspace_root) if workspace_root is not None else self._root.parent
        self._max_lines = max_lines
        self._max_bytes = max_bytes
        self._retention = retention
        self._counter = 0
        self._counter_lock = asyncio.Lock()
        self._own_folder(self._root)

    # ---- public surface --------------------------------------------------

    @property
    def root(self) -> Path:
        """The ``.tmp/`` directory this store manages."""
        return self._root

    async def output(
        self,
        text: str,
        *,
        session_id: str,
        max_lines: int | None = None,
        max_bytes: int | None = None,
        direction: Literal["head", "tail"] = "head",
    ) -> TruncatedOutput:
        """``text`` unchanged when under both limits; else write it all to the session's folder and return a preview and
        path.

        ``max_lines`` and ``max_bytes`` override the store's defaults for this call.
        """
        _validate_session_id(session_id)
        line_limit = max_lines if max_lines is not None else self._max_lines
        byte_limit = max_bytes if max_bytes is not None else self._max_bytes
        if line_limit < 1:
            raise ValueError("max_lines must be >= 1")
        if byte_limit < 1:
            raise ValueError("max_bytes must be >= 1")

        encoded = text.encode("utf-8")
        line_count = text.count("\n") + (0 if text.endswith("\n") or text == "" else 1)
        if len(encoded) <= byte_limit and line_count <= line_limit:
            return TruncatedOutput(content=text, truncated=False, output_path=None)

        path = await self.write(text, session_id=session_id)
        preview = _build_preview(
            text,
            line_limit=line_limit,
            byte_limit=byte_limit,
            direction=direction,
            path=path,
        )
        return TruncatedOutput(
            content=preview,
            truncated=True,
            output_path=str(path),
        )

    async def write(self, text: str, *, session_id: str) -> Path:
        """Write ``text`` to a fresh file in the session's folder, whatever its size; returns the absolute path."""
        _validate_session_id(session_id)
        session_dir = self._root / session_id
        filename = await self._next_filename()
        path = session_dir / filename

        def _store() -> None:
            self._own_folder(self._root)
            self._own_folder(session_dir)
            rooted.write(self._workspace_root, path, text.encode("utf-8"))

        await asyncio.to_thread(_store)
        logger.debug(
            "LocalTruncationStore wrote cache file",
            extra={
                "session_id": session_id,
                "path": str(path),
                "size_bytes": len(text.encode("utf-8")),
            },
        )
        return path

    async def cleanup(self) -> int:
        """Delete files past retention and return how many; empty session folders stay."""
        cutoff_nanos = time.time_ns() - int(self._retention.total_seconds() * 1_000_000_000)
        removed = await asyncio.to_thread(self._sweep, cutoff_nanos)
        if removed:
            logger.info(
                "LocalTruncationStore retention sweep removed cache files",
                extra={"removed": removed, "root": str(self._root)},
            )
        return removed

    async def cleanup_session(self, session_id: str) -> int:
        """Remove an ENDED session's cache folder at once; returns the number of files removed."""
        _validate_session_id(session_id)
        session_dir = self._root / session_id
        if await asyncio.to_thread(rooted.lstat, self._workspace_root, session_dir) is None:
            return 0
        count = sum(1 for name in await asyncio.to_thread(self._files, session_dir) if _FILENAME_PATTERN.match(name) is not None)
        await asyncio.to_thread(rooted.rmtree, self._workspace_root, session_dir)
        logger.info(
            "LocalTruncationStore reaped session cache directory",
            extra={"session_id": session_id, "removed": count},
        )
        return count

    def start_background_cleanup(
        self,
        *,
        interval_seconds: float = _BACKGROUND_INTERVAL_SECONDS,
    ) -> asyncio.Task[None]:
        """Run :meth:`cleanup` periodically; the caller cancels the returned task. One failed sweep is logged, not
        fatal.
        """
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        return asyncio.create_task(self._background_loop(interval_seconds))

    # ---- internals -------------------------------------------------------

    def _own_folder(self, folder: Path) -> None:
        """Make ``folder``, one of the store's own: a link left in its place is removed, never followed."""
        rooted.drop_link(self._workspace_root, folder)
        rooted.makedirs(self._workspace_root, folder)

    def _files(self, session_dir: Path) -> list[str]:
        """The regular files of one session's folder; none for a folder that is not there or is not one."""
        try:
            return [name for name, info in rooted.listdir(self._workspace_root, session_dir) if stat.S_ISREG(info.st_mode)]
        except OSError:
            return []

    def _sweep(self, cutoff_nanos: int) -> int:
        try:
            sessions = rooted.listdir(self._workspace_root, self._root)
        except OSError:
            return 0
        removed = 0
        for session_id, info in sessions:
            if not stat.S_ISDIR(info.st_mode):
                continue
            session_dir = self._root / session_id
            for name in self._files(session_dir):
                match = _FILENAME_PATTERN.match(name)
                if match is None or int(match.group(1)) >= cutoff_nanos:
                    continue
                try:
                    rooted.unlink(self._workspace_root, session_dir / name)
                    removed += 1
                except OSError:  # gone already, or swapped for a link: one folder does not stop the sweep
                    continue
        return removed

    async def _next_filename(self) -> str:
        """Return a fresh ``tool_<nanos>_<counter>.txt`` name."""
        async with self._counter_lock:
            self._counter += 1
            counter = self._counter
        nanos = time.time_ns()
        return f"tool_{nanos}_{counter:08d}.txt"

    async def _background_loop(self, interval_seconds: float) -> None:
        while True:
            await asyncio.sleep(interval_seconds)
            try:
                await self.cleanup()
            except asyncio.CancelledError:
                # Propagate cancellation so the caller can detect shutdown.
                raise
            except Exception as exc:  # noqa: BLE001 -- never let the loop die
                logger.warning(
                    "LocalTruncationStore background cleanup failed",
                    extra={"error": str(exc), "root": str(self._root)},
                )


def _validate_session_id(session_id: str) -> None:
    """Reject session ids that would let writes escape ``<root>/<session_id>/``."""
    if not session_id:
        raise ValueError("session_id must be non-empty")
    if "/" in session_id or "\\" in session_id or session_id in (".", ".."):
        raise ValueError(f"session_id contains illegal characters: {session_id!r}")
    if "\x00" in session_id:
        raise ValueError("session_id contains a null byte")


def _build_preview(
    text: str,
    *,
    line_limit: int,
    byte_limit: int,
    direction: Literal["head", "tail"],
    path: Path,
) -> str:
    """A head- or tail-anchored preview bounded by whichever of the line and byte caps hits first."""
    lines = text.splitlines(keepends=True)
    if direction == "head":
        slice_lines = lines[:line_limit]
    else:
        slice_lines = lines[-line_limit:] if line_limit < len(lines) else lines
    preview = "".join(slice_lines)
    encoded = preview.encode("utf-8")
    if len(encoded) > byte_limit:
        if direction == "head":
            preview = encoded[:byte_limit].decode("utf-8", errors="ignore")
        else:
            preview = encoded[-byte_limit:].decode("utf-8", errors="ignore")
    hint = (
        f"\n\nThe tool call succeeded but the output was truncated.\n"
        f"Full output saved to: {path}\n"
        f"Use grep to search the full content or read with offset/limit "
        f"to view specific sections."
    )
    return preview + hint


__all__ = [
    "LocalTruncationStore",
    "TruncatedOutput",
]
