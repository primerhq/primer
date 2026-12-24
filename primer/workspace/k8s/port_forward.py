"""Reach a workspace pod through ``kubectl port-forward``: one :class:`PortForward` per workspace, restarted if it died.

kubectl picks the loopback port and prints it. Its output is untrusted: the port is read by a strict pattern from the
first 4 KiB, both streams are drained in pieces, and only a bounded cleaned line may be logged. The process has its own
session, its group is killed and it is awaited on every path, a cancel included.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
from pathlib import Path

from primer.common.process_group import NEW_SESSION, kill_process_group
from primer.model.except_ import ConfigError
from primer.workspace.runtime.url import RUNTIME_PORT

logger = logging.getLogger(__name__)

# The port kubectl prints is read from at most this many bytes of its first line (untrusted text, never a whole dump).
_MAX_FIRST_LINE_BYTES = 4 * 1024
# The deadline for kubectl to print its first line after it starts.
_READY_TIMEOUT_S = 15.0
# A strict match: nothing but the line ``Forwarding from 127.0.0.1:<port> -> 5959`` (the port in the pod is fixed).
_PORT_LINE = re.compile(rb"^Forwarding from 127\.0\.0\.1:(\d{1,5}) -> " + str(RUNTIME_PORT).encode() + rb"\r?\n\Z")
# Only this much of a kubectl line may appear in an error or a log line, ever.
_MAX_SAID = 200
# The drain reads the pipes in pieces of this size: kubectl never blocks on a full pipe, and memory stays bounded.
_CHUNK = 4096


def _clean(text: str) -> str:
    """One bounded, printable line of kubectl output, safe to show (no newlines, capped)."""
    first = text.split("\n", 1)[0].strip()
    printable = "".join(ch for ch in first if ch.isprintable())
    return printable[:_MAX_SAID]


def _read_port(first_line: bytes) -> int | None:
    """The loopback port kubectl reports, or None when the line does not match the strict pattern."""
    match = _PORT_LINE.match(first_line)
    if match is None:
        return None
    port = int(match.group(1))
    if 1 <= port <= 65535:
        return port
    return None


async def _kill_and_wait(proc: asyncio.subprocess.Process) -> None:
    """Kill the process (with its group, where the system has process groups) and ALWAYS await it, shielded, so no
    orphan holds a port even when the caller is being cancelled."""
    await asyncio.shield(kill_process_group(proc))


class PortForward:
    """One ``kubectl port-forward`` for one pod, started on first use: ``url()`` gives the loopback address (one caller
    at a time; a dead process is restarted), ``aclose()`` ends it.
    """

    def __init__(
        self,
        *,
        kubectl: str,
        kubeconfig: str | None,
        context: str | None,
        namespace: str,
        pod_name: str,
        ready_timeout: float = _READY_TIMEOUT_S,
    ) -> None:
        self._kubectl = kubectl
        self._kubeconfig = kubeconfig
        self._context = context
        self._namespace = namespace
        self._pod_name = pod_name
        self._ready_timeout = ready_timeout
        self._proc: asyncio.subprocess.Process | None = None
        self._url: str | None = None
        self._lock = asyncio.Lock()
        # The drain tasks of the current process (stdout and stderr), cancelled and awaited on every stop or restart.
        self._drainers: list[asyncio.Task[None]] = []
        # The first line of each stream (at most 4 KiB): the port from stdout, the error text from stderr.
        self._stdout_first: bytes | None = None
        self._stderr_first: bytes | None = None
        # Set when stdout's first line arrives (the port read) or the process ends (the error read): the ready wait
        # below wakes on it instead of polling.
        self._first_line = asyncio.Event()
        self._proc_done = asyncio.Event()
        self._reaper: asyncio.Task[None] | None = None

    def _argv(self) -> list[str]:
        argv = [self._kubectl]
        if self._kubeconfig is not None:
            argv += ["--kubeconfig", os.path.expanduser(self._kubeconfig)]
        if self._context is not None:
            argv += ["--context", self._context]
        argv += [
            "-n", self._namespace,
            "port-forward",
            "--address", "127.0.0.1",
            f"pod/{self._pod_name}",
            f":{RUNTIME_PORT}",
        ]
        return argv

    async def url(self) -> str:
        """The loopback address of the forwarded port, starting (or restarting) the process when needed."""
        async with self._lock:
            if self._url is None or self._proc is None or self._proc.returncode is not None:
                await self._start()
            return self._url  # type: ignore[return-value]

    async def _start(self) -> None:
        await self._stop_drainers()  # those of a process that ended may still wait for the end of its output
        argv = self._argv()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.DEVNULL,
                **NEW_SESSION,  # its own session: a kill takes the group, never the platform's
            )
        except FileNotFoundError:
            raise ConfigError(f"{self._kubectl} is not installed on this machine") from None
        except PermissionError:
            raise ConfigError(f"{self._kubectl} is not executable on this machine") from None
        self._proc = proc
        self._stdout_first = None
        self._stderr_first = None
        self._first_line.clear()
        self._proc_done.clear()
        # Both streams are drained from the start, each in its own task: kubectl never blocks on a full pipe, and the
        # first line of each is captured for the port read and the error text.
        self._drainers = [
            asyncio.create_task(self._drain(proc.stdout, "stdout"), name=f"port-forward-{self._pod_name}-stdout"),
            asyncio.create_task(self._drain(proc.stderr, "stderr"), name=f"port-forward-{self._pod_name}-stderr"),
        ]
        # A waiter for the process's end (the error text is on stderr by then), so a kubectl that dies is
        # noticed at once.
        self._reaper = asyncio.create_task(self._await_exit(proc), name=f"port-forward-{self._pod_name}-reaper")
        try:
            status, first_line = await self._await_port(proc)
            if status == "timeout":
                raise ConfigError(
                    f"kubectl port-forward to pod {self._pod_name!r} did not report a port within "
                    f"{self._ready_timeout:g}s"
                )
            if status == "exited":
                # kubectl ended before printing a port line: its first stderr line is why.
                said = self._cleaned_stderr()
                raise ConfigError(
                    f"kubectl could not reach pod {self._pod_name!r}: {said}" if said
                    else f"kubectl could not reach pod {self._pod_name!r}: kubectl ended without a port line"
                )
            port = _read_port(first_line)
            if port is None:
                said = self._cleaned_stderr()
                raise ConfigError(
                    f"kubectl could not reach pod {self._pod_name!r}: {said}" if said
                    else f"kubectl could not reach pod {self._pod_name!r}: no port line, and kubectl said nothing"
                )
            self._url = f"ws://127.0.0.1:{port}/"
            logger.debug("port-forward for pod %s: listening on %s", self._pod_name, self._url)
        except BaseException:
            # Kill and await the process and drains, shielded, so a failure or cancel mid-start leaves nothing behind.
            await _kill_and_wait(proc)
            await self._stop_drainers()
            if self._proc is proc:
                self._proc = None
            self._url = None
            raise
        # A healthy start: an aclose() that raced this start (it killed the process without the lock) ends it here, so
        # the drains and the reaper stop with the process instead of outliving it.
        if proc.returncode is not None:
            await self._stop_drainers()
            if self._proc is proc:
                self._proc = None
            self._url = None

    async def _await_port(self, proc: asyncio.subprocess.Process) -> tuple[str, bytes | None]:
        """Wait for the port line, the process's end or the deadline: ``("line", line)``, ``("exited", None)`` or
        ``("timeout", None)``.
        """
        try:
            async with asyncio.timeout(self._ready_timeout):
                first = asyncio.ensure_future(self._first_line.wait())
                done = asyncio.ensure_future(self._proc_done.wait())
                finished, _ = await asyncio.wait({first, done}, return_when=asyncio.FIRST_COMPLETED)
                for task in (first, done):
                    if not task.done():
                        task.cancel()
                if self._stdout_first is not None:
                    return "line", self._stdout_first
                if proc.returncode is not None:
                    return "exited", None
                if first in finished:
                    # The drain ended without a first line (the process ended): give the stderr drain its moment.
                    return "exited", None
                return "timeout", None
        except TimeoutError:
            return "timeout", None

    async def _await_exit(self, proc: asyncio.subprocess.Process) -> None:
        """When the process ends, let the drains reach end of output, then set ``_proc_done``.

        The reaper is not in the list it stops, so it never awaits itself.
        """
        try:
            await proc.wait()
        except Exception:  # noqa: BLE001 - a reaper that cannot wait still lets the deadline end the wait
            pass
        finally:
            # The process is gone: give the drains a moment to read the end of their pipes, then cancel what is left.
            drains = [task for task in self._drainers if not task.done()]
            if drains:
                await asyncio.wait(drains, timeout=1.0)
                for task in drains:
                    if not task.done():
                        task.cancel()
                for task in drains:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
            self._drainers = []
            self._reaper = None
            self._proc_done.set()

    def _cleaned_stderr(self) -> str:
        """The first stderr line of this process, bounded and printable (untrusted text: never shown whole)."""
        if self._stderr_first is None:
            return ""
        return _clean(self._stderr_first.decode("utf-8", "replace"))

    async def _drain(self, stream: asyncio.StreamReader, which: str) -> None:
        """Consume a stream in bounded pieces, keeping only its first line (collected across reads, at most 4 KiB)."""
        collecting = True
        collected = bytearray()
        while True:
            piece = await stream.read(_CHUNK)
            if not piece:
                break
            if collecting:
                collected.extend(piece)
                newline = collected.find(b"\n")
                if newline != -1:
                    # The first line is complete: keep it (up to the newline) and stop collecting.
                    first = bytes(collected[: newline + 1])
                    if which == "stdout":
                        self._stdout_first = first[:_MAX_FIRST_LINE_BYTES]
                        self._first_line.set()  # the ready wait wakes on the port line
                    else:
                        self._stderr_first = first[:_MAX_FIRST_LINE_BYTES]
                    collecting = False
                    said = _clean(first.decode("utf-8", "replace"))
                    logger.debug("port-forward pod %s %s: %s", self._pod_name, which, said)
                elif len(collected) >= _MAX_FIRST_LINE_BYTES:
                    # 4 KiB read without a newline: the line is longer than the cap, so it can never match; keep the
                    # bounded prefix and stop collecting.
                    first = bytes(collected[:_MAX_FIRST_LINE_BYTES])
                    if which == "stdout":
                        self._stdout_first = first
                        self._first_line.set()
                    else:
                        self._stderr_first = first
                    collecting = False
                    logger.debug(
                        "port-forward pod %s %s: first line longer than %d bytes",
                        self._pod_name, which, _MAX_FIRST_LINE_BYTES,
                    )
                else:
                    # Still no newline and under the cap: keep collecting the line.
                    logger.debug("port-forward pod %s %s: %d bytes", self._pod_name, which, len(piece))
            else:
                logger.debug("port-forward pod %s %s: %d bytes", self._pod_name, which, len(piece))

    async def _stop_drainers(self) -> None:
        """Cancel and await the drain and reaper tasks, so none outlives its process (a cancel cannot orphan them)."""
        tasks = [*self._drainers]
        if self._reaper is not None:
            tasks.append(self._reaper)
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._drainers = []
        self._reaper = None

    async def _kill(self, proc: asyncio.subprocess.Process) -> None:
        """Kill the process in its own group, stop its drainers and ALWAYS await it, so no orphan holds a port."""
        await _kill_and_wait(proc)
        await self._stop_drainers()

    async def aclose(self) -> None:
        """End the process and wait, without queueing behind an in-flight ``url()``: kill BEFORE taking the lock."""
        proc = self._proc
        if proc is not None and proc.returncode is None:
            await _kill_and_wait(proc)
        async with self._lock:
            if self._proc is not None:
                await self._stop_drainers()
                self._proc = None
            self._url = None


__all__ = ["PortForward"]