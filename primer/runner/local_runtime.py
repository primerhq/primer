"""One workspace's runtime process on this machine: start it, hear that it listens, stop it.

The token is made here, handed over on standard input and kept in memory. Standard input stays open for the life of
the process: when this runner closes it, or dies, the runtime stops by itself (``PRIMER_RUNTIME_PARENT_PIPE``).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import signal
import socket
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from primer.runner import policy

log = logging.getLogger(__name__)

#: How long a new runtime has to say that it listens.
START_WAIT_S = 15.0
#: How long a runtime has to stop by itself, and then to be gone once it is killed.
STOP_WAIT_S = 5.0
_ATTEMPTS = 2
_KEPT_OUTPUT = 2000
#: A runtime is a process group of its own: a Ctrl+C at the runner's console must not reach it past the runner.
#: 0x200 is CREATE_NEW_PROCESS_GROUP.
_OWN_GROUP: dict[str, Any] = {"creationflags": 0x200} if sys.platform == "win32" else {"start_new_session": True}


@dataclass(frozen=True)
class RunningRuntime:
    process: asyncio.subprocess.Process
    url: str
    token: str = field(repr=False)
    drain: asyncio.Task[None] = field(repr=False)

    @property
    def alive(self) -> bool:
        return self.process.returncode is None


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def start_runtime(
    command: Callable[[int], tuple[list[str], dict[str, str]]], *, cwd: Path
) -> RunningRuntime | None:
    """Start a runtime with a new token on a new port, and on a second port when the first does not work.

    ``command`` gives the arguments and the environment for a port. Returns None when neither attempt listened.
    The runtime's own "Running on" line, on a pipe only it holds, is what says the port is its own: whatever else
    may answer on a port is never given the token.
    """
    for _ in range(_ATTEMPTS):
        port = free_port()
        argv, env = command(port)
        process = await asyncio.create_subprocess_exec(
            *argv, cwd=cwd, env=env, **_OWN_GROUP,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        token = secrets.token_urlsafe(32)
        output = bytearray()
        try:
            async with asyncio.timeout(START_WAIT_S):
                process.stdin.write(token.encode() + b"\n")
                await process.stdin.drain()
                listens = await _hears(process.stdout, f"Running on http://127.0.0.1:{port} ".encode(), output)
        except (TimeoutError, ConnectionError):
            listens = False
        except BaseException:  # a cancel: nothing may be left running that nobody holds
            await _stop_group(process)
            raise
        if listens:
            drain = asyncio.create_task(_drain(process))
            return RunningRuntime(process=process, url=f"ws://127.0.0.1:{port}/", token=token, drain=drain)
        await _stop_group(process)
        log.warning(
            "a workspace runtime did not start (exit code %s): %s",
            process.returncode, output.decode(errors="replace"),
        )
    return None


async def stop_runtime(running: RunningRuntime) -> None:
    # A runtime that ended and whose output is read to the end has had its group ended with it: the number may be
    # somebody else's by now, so nothing is sent to it.
    if running.alive or not running.drain.done():
        await _stop_group(running.process)
        running.drain.cancel()
    running.process.stdin.close()


async def _stop_group(process: asyncio.subprocess.Process) -> None:
    """Close the runtime's input, which stops it, and kill after the wait: on Unix its process group, with what it left
    there; on Windows the runtime, whose job then ends everything it started."""
    process.stdin.close()
    await _wait(process)
    if not policy.WINDOWS:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
    elif process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
    await _wait(process)


async def _wait(process: asyncio.subprocess.Process) -> None:
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(STOP_WAIT_S):
            await process.wait()


async def _hears(stream: asyncio.StreamReader, line: bytes, seen: bytearray) -> bool:
    """Whether *line* arrives before the output ends. ``seen`` keeps the end of the output for the log."""
    while chunk := await stream.read(4096):
        seen += chunk
        if line in seen:
            return True
        del seen[:-_KEPT_OUTPUT]
    return False


async def _drain(process: asyncio.subprocess.Process) -> None:
    """Read the runtime's output: unread, it would stop the runtime when the pipe is full. The output ends when the
    runtime does, and what it left in its group is killed at that moment (on Windows its job already has)."""
    while await process.stdout.read(65536):
        pass
    await process.wait()
    if not policy.WINDOWS:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)


__all__ = ["START_WAIT_S", "STOP_WAIT_S", "RunningRuntime", "free_port", "start_runtime", "stop_runtime"]
