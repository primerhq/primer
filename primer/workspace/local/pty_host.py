"""The PTY of a local workspace terminal, hosted in the API process (cwd = the workspace root).

A deliberate copy of ``primer_runtime.pty_op`` (the packages stay decoupled). The terminal is enabled for every
workspace; its endpoint is auth-gated, and the workspace is the sandbox boundary.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import pty
import shutil
import signal
import struct
import sys
import termios
from collections.abc import AsyncIterator
from pathlib import Path

from primer.common.process_group import inherit_only_stdio, start_to_the_end
from primer.model.workspace import WorkspaceTemplate
from primer.workspace.local.confine import (
    confine,
    confinement_applies,
    confined_env,
    current_policy,
    prepare_workspace,
)

logger = logging.getLogger(__name__)

_READ_CHUNK = 65536

# Bound on the output queue (about 16 MiB of 64 KiB chunks): a runaway child with a slow consumer drops the OLDEST
# chunk.
_OUTPUT_QUEUE_MAX_CHUNKS = 256

# Cap on stdin bytes queued for a program that is not reading: a paste past it is dropped whole with a warning (the
# non-blocking master lets the rest wait for the loop's writer callback).
_STDIN_PENDING_MAX = 1024 * 1024


def _enqueue_output(queue: "asyncio.Queue[bytes]", data: bytes) -> bool:
    """Put *data* on the bounded queue, dropping the OLDEST chunk when full (True if one was dropped).

    The ``b""`` EOF sentinel always lands.
    """
    try:
        queue.put_nowait(data)
        return False
    except asyncio.QueueFull:
        dropped = False
        try:
            queue.get_nowait()
            dropped = True
        except asyncio.QueueEmpty:
            pass
        try:
            queue.put_nowait(data)
        except asyncio.QueueFull:
            pass
        return dropped


#: All the shell keeps of the server's environment: its database URLs and provider keys stay out.
_SHELL_ENV_KEPT = frozenset({"PATH", "HOME", "LANG", "TERM", "USER", "SHELL", "TZ"})


def _shell_env(workspace_env: dict[str, str]) -> dict[str, str]:
    """The terminal shell's environment: the kept server variables (``LC_*`` included), the workspace env, a default TERM."""
    env = {k: v for k, v in os.environ.items() if k in _SHELL_ENV_KEPT or k.startswith("LC_")}
    env.update(workspace_env)
    env.setdefault("TERM", "xterm-256color")
    return env


def _default_shell() -> list[str]:
    """Return the argv for a login shell: ``$SHELL`` → bash → sh, ``-l``."""
    shell = os.environ.get("SHELL")
    if not shell:
        shell = shutil.which("bash") or "/bin/bash"
        if not os.path.exists(shell):
            shell = "/bin/sh"
    return [shell, "-l"]


def _set_winsize(fd: int, cols: int, rows: int) -> None:
    """Set the window size (``TIOCSWINSZ``), clamped to [1, 1000]: client values outside uint16 raise ``struct.error``,
    not OSError.
    """
    cols = max(1, min(int(cols), 1000))
    rows = max(1, min(int(rows), 1000))
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))


class LocalPtySession:
    """One interactive PTY rooted at a local workspace folder.

    ``start()``, then ``output()`` yields bytes until the child exits; ``write``, ``resize``, ``close``; ``exit_code``
    after.
    """

    def __init__(
        self,
        *,
        root: Path,
        cols: int = 80,
        rows: int = 24,
        env: dict[str, str] | None = None,
        cmd: list[str] | None = None,
        template: WorkspaceTemplate | None = None,
    ) -> None:
        self._root = Path(root)
        self._cols = cols
        self._rows = rows
        self._env = env or {}
        self._cmd = cmd or _default_shell()
        # The template's admin-only ``privileged`` flag decides at spawn time whether the shell is sandboxed.
        self._template = template

        self._master_fd: int | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(
            maxsize=_OUTPUT_QUEUE_MAX_CHUNKS
        )
        self._dropped_chunks = 0
        self._pending = bytearray()  # stdin the pty could not take yet, drained by the loop's writer callback
        self._exit_code: int | None = None
        self._started = False
        self._finalized = False

    @property
    def exit_code(self) -> int | None:
        """The child's return code, available once the PTY has closed."""
        return self._exit_code

    async def start(self) -> None:
        """Spawn the shell attached to a fresh pty and begin draining it."""
        if self._started:
            return
        self._started = True

        proc_env = _shell_env(self._env)
        # A non-privileged template's shell is sandboxed, with HOME moved; a host that cannot sandbox raises before any
        # spawn.
        cmd = self._cmd
        if confinement_applies(self._template):
            policy = current_policy()
            cmd = confine(
                cmd,
                workspace_root=self._root,
                policy=policy,
                shell=False,
                state_path=getattr(self._template, "state_path", ".state"),
                env=proc_env,
            )
            # The per-workspace HOME and temp folder must exist before the
            # shell runs: confined_env is pure by design.
            await asyncio.to_thread(prepare_workspace, self._root, policy)
            proc_env = confined_env(proc_env, workspace_root=self._root, policy=policy)

        master_fd, slave_fd = pty.openpty()
        os.set_blocking(master_fd, False)  # a write the pty cannot take must never block the API loop (P3-N1)
        self._master_fd = master_fd

        def _child_preexec() -> None:
            os.setsid()
            try:
                fcntl.ioctl(slave_fd, termios.TIOCSCTTY, 0)
            except OSError:
                pass
            if sys.platform == "linux":
                inherit_only_stdio()

        try:
            _set_winsize(master_fd, self._cols, self._rows)
            self._proc = await start_to_the_end(asyncio.create_subprocess_exec(
                *cmd,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                cwd=str(self._root),
                env=proc_env,
                preexec_fn=_child_preexec,
            ))
        finally:
            os.close(slave_fd)

        loop = asyncio.get_running_loop()

        def _on_readable() -> None:
            try:
                data = os.read(master_fd, _READ_CHUNK)
            except BlockingIOError:
                return  # nothing to read after all; not EOF
            except OSError:
                data = b""  # EIO on Linux after the child exits == EOF
            if _enqueue_output(self._queue, data):
                self._dropped_chunks += 1
            if not data:
                if self._dropped_chunks:
                    logger.warning(
                        "local pty dropped %d output chunk(s): consumer "
                        "could not keep up (queue capped at %d chunks)",
                        self._dropped_chunks, _OUTPUT_QUEUE_MAX_CHUNKS,
                    )
                loop.remove_reader(master_fd)

        loop.add_reader(master_fd, _on_readable)

    async def output(self) -> AsyncIterator[bytes]:
        """Yield pty output bytes until the child exits, then finalise."""
        while True:
            chunk = await self._queue.get()
            if not chunk:
                await self._finalize()
                return
            yield chunk

    async def write(self, data: bytes) -> None:
        """Write browser stdin to the non-blocking master without blocking the loop; the rest queues for the writer
        callback.

        Input past ``_STDIN_PENDING_MAX`` is dropped with a warning; ``OSError`` means the pty is gone.
        """
        if self._master_fd is None or self._finalized:
            return
        if len(self._pending) + len(data) > _STDIN_PENDING_MAX:
            logger.warning(
                "local pty dropped %d stdin bytes: %d are already waiting for the program to read them (cap %d)",
                len(data), len(self._pending), _STDIN_PENDING_MAX,
            )
            return
        if self._pending:
            self._pending += data  # behind what is already queued
            return
        mv = memoryview(data)
        while mv:
            try:
                written = os.write(self._master_fd, mv)
            except BlockingIOError:
                self._pending += mv
                asyncio.get_running_loop().add_writer(self._master_fd, self._drain_stdin)
                return
            except OSError:
                return
            if written <= 0:
                return
            mv = mv[written:]

    def _drain_stdin(self) -> None:
        """Writer callback: hand the pty what it takes of the queued input; stop watching once it is all written."""
        master_fd = self._master_fd
        if master_fd is None:
            return
        try:
            written = os.write(master_fd, self._pending)
        except BlockingIOError:
            return
        except OSError:
            written = len(self._pending)  # pty gone: drop the rest
        del self._pending[:written]
        if not self._pending:
            asyncio.get_running_loop().remove_writer(master_fd)

    async def resize(self, cols: int, rows: int) -> None:
        """Change the terminal window size."""
        self._cols, self._rows = cols, rows
        if self._master_fd is None or self._finalized:
            return
        try:
            _set_winsize(self._master_fd, cols, rows)
        except (OSError, ValueError, TypeError):
            # OSError: pty gone. ValueError/TypeError: garbage cols/rows
            # from a malformed control frame — drop, never propagate.
            pass

    async def close(self) -> None:
        """Terminate the child and release the pty (idempotent)."""
        await self._finalize()

    async def _finalize(self) -> None:
        if self._finalized:
            return
        self._finalized = True

        master_fd = self._master_fd
        loop = asyncio.get_running_loop()
        if master_fd is not None:
            try:
                loop.remove_reader(master_fd)
                loop.remove_writer(master_fd)
            except (ValueError, OSError):
                pass
            self._pending.clear()

        proc = self._proc
        if proc is not None:
            if proc.returncode is None:
                # SIGHUP is what an interactive shell honours. killpg ONLY once the child leads its own group (pgid ==
                # pid): before its setsid it still shares OUR group, and killpg would signal this whole process.
                # os.kill, not proc.send_signal: that one collects a shell that just ended, and asyncio reports 255.
                try:
                    pgid = os.getpgid(proc.pid)
                    if pgid == proc.pid:
                        os.killpg(pgid, signal.SIGHUP)
                    else:
                        os.kill(proc.pid, signal.SIGHUP)
                except (ProcessLookupError, PermissionError, OSError):
                    try:
                        os.kill(proc.pid, signal.SIGHUP)
                    except ProcessLookupError:
                        pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except (TimeoutError, ProcessLookupError):
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    try:
                        await proc.wait()
                    except ProcessLookupError:
                        pass
            self._exit_code = proc.returncode if proc.returncode is not None else -1
        else:
            self._exit_code = -1

        if master_fd is not None:
            try:
                os.close(master_fd)
            except OSError:
                pass
            self._master_fd = None


__all__ = ["LocalPtySession"]
