"""Where a python tool runs: in a hardened subprocess next to the worker (or the API), never in a workspace.

It runs under ``-I -S`` with no PYTHONPATH, never primer's site-packages: a tool that can ``import primer.storage`` has
primer's database credentials. The isolation level achieved is reported, never assumed (``rlimit-only`` stops neither
file reads nor egress), and where it is too weak only an admin writes the code (:func:`confines_tools`).
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import functools
import json
import logging
import os
import platform
import shutil
import socket
import ssl
import sys
import sysconfig
import tempfile
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import Any

from primer.common import hardening
from primer.common.own_time import off_the_clock
from primer.common.process_group import command_session, kill_process_group, start_to_the_end
from primer.toolset.python_runner._shim import SHIM_SOURCE
from primer.toolset.python_runner.network import connect_for
from primer.toolset.python_runner.protocol import ShimResponse, parse_response

logger = logging.getLogger(__name__)

# A tool gets a minimal PATH and nothing else. Notably no PYTHONPATH: see the
# module docstring.
_BASE_ENV = {"PATH": "/usr/bin:/bin"}

# What the host holds of a tool's output: one line of it, and the end of stderr for a crash report.
STDOUT_CAP_BYTES = 16 * 1024 * 1024
STDERR_TAIL_BYTES = 64 * 1024

# macOS gives a process no limit for its memory, so the host looks at what it uses this often.
_MEMORY_LOOK_S = 0.1

#: What primer says to a call from the code: ``(tool, arguments)`` in, ``{"ok": True, "text"}`` or ``{"ok": False,
#: "error": {"type", "message"}}`` out. It raises nothing but a cancel.
Answer = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


def _escape_sbpl_literal(value: str) -> str:
    """Escape a string for a seatbelt profile string literal (a backslash, then a double quote)."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _macos_sandbox_profile(scratch: str) -> str:
    """A seatbelt profile that denies by default and lets one call read what Python itself needs and write only its
    scratch dir and ``/dev/null`` (a redirect to it needs that). What a file is called, its size, times and owner stay
    visible, as under Landlock.

    Every path is resolved first: seatbelt matches ``subpath`` against the RESOLVED target, and macOS's temp dir
    is a symlink (``/var``).
    """
    def below(*paths: str) -> str:
        return " ".join(f'(subpath "{_escape_sbpl_literal(path)}")' for path in sorted({os.path.realpath(p) for p in paths}))

    return (
        "(version 1)"
        "(deny default)"
        "(allow process-exec)"        # the interpreter itself; without process-fork the code starts no other process
        + hardening.MACOS_OWN_SIGNALS_RULE
        + "(allow sysctl-read)"
        + "".join(hardening.MACOS_PROCESS_INFO_RULES)
        + "(allow file-read-metadata)"
        + '(allow file-read* (literal "/"))'      # a program does not start without it
        + f"(allow file-read* {below(*_MACOS_READ, *_readable_paths(), scratch)})"
        + f"(allow file-write* {below(scratch)})"
        '(allow file-write* (literal "/dev/null"))'
        "(deny network*)"
        # Of a connection that primer hands over: every client sets one, and TLS reads one.
        "(if (defined? 'socket-option-get) (allow socket-option-get socket-option-set))"
    )


class IsolationLevel(str, Enum):
    """What the runner can actually enforce, not what it aspires to."""

    LANDLOCK = "landlock"
    SECCOMP = "seccomp"
    SANDBOX_EXEC = "sandbox-exec"
    RLIMIT_ONLY = "rlimit-only"


def detect_landlock_abi() -> int:
    """The kernel's Landlock ABI version (``landlock_create_ruleset`` with the VERSION flag), or 0 where Landlock is missing or switched off."""
    if platform.system() != "Linux":
        return 0
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return max(int(libc.syscall(ctypes.c_long(444), None, ctypes.c_size_t(0), ctypes.c_uint32(1))), 0)
    except (OSError, AttributeError):
        return 0


# Readable by a tool (a missing path is skipped): system libraries, name resolution and TLS files, zone data,
# ``/dev/urandom``. ``_readable_paths`` adds the interpreter's stdlib and the ssl module's certificate paths.
_READ = (
    "/usr/lib", "/usr/lib64", "/usr/local/lib", "/lib", "/lib64", "/etc/ld.so.cache",
    "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/gai.conf", "/etc/host.conf", "/etc/localtime",
    "/etc/ssl", "/etc/pki", "/usr/share/ca-certificates", "/usr/share/zoneinfo",
    "/dev/urandom",
)
_LANDLOCK_READ_WRITE = ("/dev/null",)
# On macOS also what a program needs to start, and the libraries that Homebrew's Python uses.
_MACOS_READ = (
    # Not /System as a whole: the volume with everybody's files is below it too.
    "/System/Library", "/System/Cryptexes", "/System/Volumes/Preboot/Cryptexes", "/Library/Apple", "/usr/share", "/usr/bin", "/bin", "/private/var/db/dyld", "/private/var/db/timezone",
    "/opt/homebrew/Cellar", "/opt/homebrew/opt", "/opt/homebrew/lib", "/usr/local/Cellar", "/usr/local/opt",
    "/dev/null", "/dev/zero", "/dev/random", "/dev/fd", "/dev/autofs_nowait", "/dev/dtracehelper",
)


def _readable_paths() -> list[str]:
    paths = list(_READ)
    paths += [sys.base_prefix, sys.base_exec_prefix, sysconfig.get_paths()["stdlib"]]
    verify = ssl.get_default_verify_paths()
    paths += [p for p in (verify.cafile, verify.capath, verify.openssl_cafile, verify.openssl_capath) if p]
    try:
        import certifi

        paths.append(certifi.where())
    except ImportError:
        pass
    home = os.path.realpath(os.path.expanduser("~"))

    def holds_the_home(path: str) -> bool:      # of the server's user, wherever the interpreter was installed
        path = os.path.realpath(path)
        return os.path.commonpath([home, path]) == path

    return sorted({p for p in paths if os.path.exists(p) and not holds_the_home(p)})


def detect_local_isolation() -> IsolationLevel:
    """What the local runner can enforce on this host."""
    if sys.platform == "darwin" and shutil.which("sandbox-exec"):
        return IsolationLevel.SANDBOX_EXEC
    if platform.system() == "Linux":
        # Landlock confines file access (the shim applies it before the tool loads); with libseccomp the tool also gets the syscall filter.
        if detect_landlock_abi() >= 1:
            return IsolationLevel.LANDLOCK
        # A system library reached through ctypes, because the shim runs under -I -S, where a pip
        # package could never load.
        if ctypes.util.find_library("seccomp"):
            return IsolationLevel.SECCOMP
        return IsolationLevel.RLIMIT_ONLY
    return IsolationLevel.RLIMIT_ONLY


@functools.cache
def confines_tools() -> bool:
    """Whether this host keeps a tool's code from primer's own files, network and processes, so that anybody may write it."""
    level = detect_local_isolation()
    return level is IsolationLevel.SANDBOX_EXEC or (
        level is IsolationLevel.LANDLOCK and ctypes.util.find_library("seccomp") is not None
    )


def warn_if_unconfined(level: IsolationLevel) -> None:
    """Warn at startup when nothing confines a tool's file reads (no Landlock); tools still run."""
    if level is IsolationLevel.LANDLOCK:
        return
    logger.warning(
        "python tools run without Landlock file confinement (isolation level %r): a tool can read any file this "
        "process's user can. Use a Linux kernel with Landlock (5.13+).", level.value,
    )


_seccomp_note_done = False


def _note_seccomp_best_effort(level: IsolationLevel) -> None:
    """Warn once per process that without libseccomp the rule for addresses is best effort (the shim
    installs no syscall filter).

    Not on macOS, where the sandbox-exec profile already denies a connection of the tool's own.
    """
    global _seccomp_note_done
    if _seccomp_note_done or level is IsolationLevel.SANDBOX_EXEC:
        return
    if ctypes.util.find_library("seccomp"):
        return
    _seccomp_note_done = True
    logger.warning(
        "no libseccomp on this host (isolation level %r): the rule for internal addresses is best effort for python "
        "tools, because the shim installs no syscall filter. Install libseccomp on Linux to enforce it.",
        level.value,
    )


def _timeout_error() -> ShimResponse:
    return ShimResponse(
        ok=False,
        error={
            "type": "TimeoutError",
            "message": "the tool exceeded its timeout and was killed",
            "traceback": "",
        },
    )


def _memory_error(limit: int) -> ShimResponse:
    return ShimResponse(
        ok=False,
        error={
            "type": "MemoryError",
            "message": f"the tool used more than {limit >> 20} MiB of memory and was killed",
            "traceback": "",
        },
    )


async def _hold_its_memory(proc: asyncio.subprocess.Process, limit: int, over: asyncio.Event) -> None:
    """Set ``over`` and kill the group of ``proc`` once its memory is over ``limit`` bytes.

    macOS only. One process is enough to look at: the sandbox lets the code start no other.
    """
    libc, usage = ctypes.CDLL(None), (ctypes.c_uint64 * 12)()      # struct rusage_info_v0; [9] is ri_phys_footprint
    while proc.returncode is None:              # a pid that ended can be another process's
        if libc.proc_pid_rusage(proc.pid, 0, usage) == 0 and usage[9] > limit:
            over.set()
            await kill_process_group(proc)
            return
        await asyncio.sleep(_MEMORY_LOOK_S)


def _output_too_large_error() -> ShimResponse:
    return ShimResponse(
        ok=False,
        error={
            "type": "OutputTooLargeError",
            "message": f"the tool wrote more than {STDOUT_CAP_BYTES >> 20} MiB of output and was killed",
            "traceback": "",
        },
    )


def refusal(kind: str, message: str) -> dict[str, Any]:
    """What the code gets as a ``PrimerError`` of type ``kind``."""
    return {"ok": False, "error": {"type": kind, "message": message}}


def _read(line: bytes) -> dict[str, Any]:
    """What a line of the tool's process asks for; nothing when it is none of ours."""
    try:
        asked = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    return asked if isinstance(asked, dict) else {}


async def _reply_to(call: dict[str, Any], answer: Answer | None) -> bytes:
    """The line to send back for a call."""
    tool, arguments = call.get("tool"), call.get("arguments")
    if not (isinstance(tool, str) and isinstance(arguments, dict)):
        reply = refusal("bad-request", "this is no call of a tool")
    elif answer is None:
        reply = refusal("not-available", "this call cannot use primer")
    else:
        reply = await answer(tool, arguments)
    data = json.dumps(reply).encode()
    if len(data) > STDOUT_CAP_BYTES:
        data = json.dumps(refusal(
            "too-large", f"the answer of {tool} is larger than {STDOUT_CAP_BYTES >> 20} MiB; what it did is done",
        )).encode()
    return data + b"\n"


async def _converse(
    proc: asyncio.subprocess.Process, ours: socket.socket, request: dict[str, Any], answer: Answer | None, clock: asyncio.Timeout,
) -> tuple[bytes | None, bytes]:
    """Send the request, answer each line of the tool's process, and return what it wrote after the last one and the end
    of its stderr. ``ours`` is the other end of its stdin. ``clock`` stands still while primer answers a call, and goes
    on while it opens a connection: that is the tool's own work.

    A pipe has no RLIMIT_FSIZE, so an endless line would fill API memory: past :data:`STDOUT_CAP_BYTES` this returns
    ``(None, b"")`` and the caller must kill the group.
    """
    loop, handed = asyncio.get_running_loop(), None

    async def send(line: bytes) -> None:
        try:
            await loop.sock_sendall(ours, line)
        except (BrokenPipeError, ConnectionResetError):
            pass          # the process is gone; its exit code and output say why

    async def hand_over(connection: socket.socket | bytes) -> None:
        nonlocal handed
        if isinstance(connection, socket.socket):
            handed = connection
            try:
                socket.send_fds(ours, [b"[]"], [connection.fileno()])
                return
            except OSError as exc:
                connection = json.dumps([str(exc)]).encode()
        await send(connection)

    async def tail() -> bytes:
        kept = bytearray()
        while chunk := await proc.stderr.read(1 << 16):
            kept += chunk
            del kept[:-STDERR_TAIL_BYTES]
        return bytes(kept)

    draining = asyncio.ensure_future(tail())
    try:
        await send(json.dumps(request).encode() + b"\n")
        out = bytearray()
        while chunk := await proc.stdout.read(1 << 16):
            out += chunk
            if len(out) > STDOUT_CAP_BYTES:
                return None, b""
            if b"\n" not in chunk:
                continue
            *lines, out = out.split(b"\n")
            for line in lines:
                if handed is not None:       # Any line says that the process has it. macOS loses one that is closed here earlier.
                    handed.close()
                asked = _read(line)
                if "connect" in asked:
                    await hand_over(await connect_for(asked))
                elif line:
                    await send(await off_the_clock(clock, _reply_to(asked, answer)))
        ours.close()
        stderr = await draining
        await proc.wait()
        return bytes(out), stderr
    finally:
        if handed is not None:
            handed.close()
        draining.cancel()


class LocalHardenedRunner:
    """Runs one shim request in a subprocess on this host, hardened as far as the platform allows."""

    def __init__(self) -> None:
        self._level = detect_local_isolation()
        _note_seccomp_best_effort(self._level)

    @property
    def isolation_level(self) -> IsolationLevel:
        return self._level

    def _argv(self, scratch: str) -> list[str]:
        base = ["-I", "-S", "-c", SHIM_SOURCE]
        if self._level is IsolationLevel.SANDBOX_EXEC:
            # The interpreter itself, not a virtual environment's link to it: the profile does not let that folder be read.
            python = os.path.realpath(sys.executable)
            return [hardening.MACOS_SANDBOX_EXEC, "-p", _macos_sandbox_profile(scratch), python, *base]
        return [sys.executable, *base]

    async def run(
        self, request: dict[str, Any], *, timeout_seconds: float, answer: Answer | None = None,
    ) -> ShimResponse:
        """``answer`` is asked for each call the code makes to primer. ``timeout_seconds`` does not count that time."""
        # One scratch dir per call: the tool's cwd, TMPDIR and only writable place. Resolved once here, so these and the
        # sandbox profile name one path even where the temp dir is a symlink (macOS /var).
        with tempfile.TemporaryDirectory(prefix="primer-tool-") as scratch:
            return await self._run_in(os.path.realpath(scratch), request, timeout_seconds, answer)

    async def _run_in(
        self, scratch: str, request: dict[str, Any], timeout_seconds: float, answer: Answer | None,
    ) -> ShimResponse:
        request = {
            **request,
            "filter": self._level is IsolationLevel.SECCOMP or (self._level is IsolationLevel.LANDLOCK and confines_tools()),
        }
        if self._level is IsolationLevel.LANDLOCK:
            request = {**request, "landlock": {
                "read": _readable_paths(), "read_write": [p for p in _LANDLOCK_READ_WRITE if os.path.exists(p)], "scratch": scratch,
            }}
        # A socket, not a pipe: an open connection goes through it too.
        ours, theirs = socket.socketpair()
        ours.setblocking(False)
        with ours:
            # Its own session, so a timeout or cancel kills the shim's whole process group; a process the tool
            # detached (setsid) survives.
            with theirs:
                proc = await start_to_the_end(asyncio.create_subprocess_exec(
                    *self._argv(scratch),
                    stdin=theirs,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env={**_BASE_ENV, "TMPDIR": scratch},
                    cwd=scratch,
                    **command_session(),
                ))
            return await self._finish(proc, ours, request, timeout_seconds, answer)

    async def _finish(
        self, proc: asyncio.subprocess.Process, ours: socket.socket, request: dict[str, Any], timeout_seconds: float, answer: Answer | None,
    ) -> ShimResponse:
        finished, limit, over = False, request["limits"]["address_space_bytes"], asyncio.Event()
        memory = asyncio.ensure_future(_hold_its_memory(proc, limit, over)) if sys.platform == "darwin" else None
        try:
            async with asyncio.timeout(timeout_seconds) as clock:
                stdout, stderr = await _converse(proc, ours, request, answer, clock)
            if over.is_set():
                return _memory_error(limit)
            if stdout is None:
                # Past the cap: the finally below kills the group.
                return _output_too_large_error()
            finished = True
        except TimeoutError:
            # RLIMIT_CPU catches only CPU-bound work: a sleeping tool needs this wall-clock kill (the finally below).
            return _timeout_error()
        finally:
            if memory is not None:
                memory.cancel()
            # Any exit but the shim finishing (timeout, cancel, error): nothing enforces the wall clock any more.
            if not finished:
                await kill_process_group(proc)

        if proc.returncode != 0 and not stdout:
            return ShimResponse(
                ok=False,
                error={
                    "type": "RunnerError",
                    "message": f"the runner exited with code {proc.returncode}",
                    "traceback": stderr.decode("utf-8", "replace")[-2000:],
                },
            )
        return parse_response(stdout.decode("utf-8", "replace"))
