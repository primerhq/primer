"""Where a python tool runs: in the workspace's sandbox, or in a hardened local subprocess.

The local one runs under ``-I -S`` with no PYTHONPATH, never primer's site-packages: a tool that can ``import
primer.storage`` has primer's database credentials. The isolation level achieved is reported, never assumed
(``rlimit-only`` stops neither file reads nor egress).
"""

from __future__ import annotations

import asyncio
import ctypes
import ctypes.util
import json
import logging
import os
import platform
import shutil
import ssl
import sys
import sysconfig
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import Any

from primer.common import hardening
from primer.common.own_time import off_the_clock
from primer.common.process_group import command_session, kill_process_group, start_to_the_end
from primer.int.sandbox import OutputTooLargeError
from primer.toolset.python_runner._shim import SHIM_SOURCE
from primer.toolset.python_runner.protocol import ShimResponse, parse_response

logger = logging.getLogger(__name__)

# A tool on the host gets a minimal PATH and nothing else. Notably no PYTHONPATH: see the
# module docstring.
_BASE_ENV = {"PATH": "/usr/bin:/bin"}

_TOO_OLD = (
    "the program in this workspace is too old for calls to primer: give the workspace a current image, or update the "
    "program on its machine"
)

# What the host holds of a tool's output: one line of it, and the end of stderr for a crash report.
STDOUT_CAP_BYTES = 16 * 1024 * 1024
STDERR_TAIL_BYTES = 64 * 1024

#: What primer says to a call from the code: ``(tool, arguments)`` in, ``{"ok": True, "text"}`` or ``{"ok": False,
#: "error": {"type", "message"}}`` out. It raises nothing but a cancel.
Answer = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


def _escape_sbpl_literal(value: str) -> str:
    """Escape a string for a seatbelt profile string literal (a backslash, then a double quote)."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _macos_sandbox_profile(scratch: str) -> str:
    """A seatbelt profile that denies by default and lets one call write only its scratch dir and ``/dev/null`` (a
    redirect to it needs that).

    ``scratch`` is resolved first: seatbelt matches ``subpath`` against the RESOLVED target, and macOS's temp dir
    is a symlink (``/var``).
    """
    resolved = _escape_sbpl_literal(os.path.realpath(scratch))
    return (
        "(version 1)"
        "(deny default)"
        "(allow process-exec)"
        "(allow process-fork)"
        + hardening.MACOS_OWN_SIGNALS_RULE
        + "(allow sysctl-read)"
        + "".join(hardening.MACOS_PROCESS_INFO_RULES)
        + "(allow file-read*)"
        + hardening.MACOS_OWN_TERMINAL_RULE
        + f'(allow file-write* (subpath "{resolved}"))'
        '(allow file-write* (literal "/dev/null"))'
        "(deny network*)"
    )


class IsolationLevel(str, Enum):
    """What the runner can actually enforce, not what it aspires to.

    ``container`` names a sandbox that is the boundary (a container or pod).
    ``bwrap`` and ``unavailable`` are the levels a machine's own runner reports
    for its host confinement (the ``ExecIsolation`` words): a workspace on a
    remote machine runs its tools in the machine's own confinement, so a
    sandbox carrying the machine's reported level is labelled with it.
    """

    CONTAINER = "container"
    LANDLOCK = "landlock"
    SECCOMP = "seccomp"
    SANDBOX_EXEC = "sandbox-exec"
    RLIMIT_ONLY = "rlimit-only"
    BWRAP = "bwrap"
    UNAVAILABLE = "unavailable"


def detect_landlock_abi() -> int:
    """The kernel's Landlock ABI version (``landlock_create_ruleset`` with the VERSION flag), or 0 where Landlock is missing or switched off."""
    if platform.system() != "Linux":
        return 0
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return max(int(libc.syscall(ctypes.c_long(444), None, ctypes.c_size_t(0), ctypes.c_uint32(1))), 0)
    except (OSError, AttributeError):
        return 0


# Readable by a tool under Landlock (a missing path is skipped): system libraries, name resolution and TLS files, zone
# data, ``/dev/urandom``. ``_landlock_read_paths`` adds the interpreter's stdlib and the ssl module's certificate paths.
_LANDLOCK_READ = (
    "/usr/lib", "/usr/lib64", "/usr/local/lib", "/lib", "/lib64", "/etc/ld.so.cache",
    "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/gai.conf", "/etc/host.conf", "/etc/localtime",
    "/etc/ssl", "/etc/pki", "/usr/share/ca-certificates", "/usr/share/zoneinfo",
    "/dev/urandom",
)
_LANDLOCK_READ_WRITE = ("/dev/null",)


def _landlock_read_paths() -> list[str]:
    paths = list(_LANDLOCK_READ)
    paths += [sys.base_prefix, sys.base_exec_prefix, sysconfig.get_paths()["stdlib"], sysconfig.get_paths()["platstdlib"]]
    verify = ssl.get_default_verify_paths()
    paths += [p for p in (verify.cafile, verify.capath, verify.openssl_cafile, verify.openssl_capath) if p]
    try:
        import certifi

        paths.append(certifi.where())
    except ImportError:
        pass
    return sorted({p for p in paths if os.path.exists(p)})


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


def warn_if_unconfined(level: IsolationLevel) -> None:
    """Warn at startup when nothing confines a tool's file reads (no Landlock, no container); tools still run."""
    if level in (IsolationLevel.LANDLOCK, IsolationLevel.CONTAINER):
        return
    logger.warning(
        "python tools run without Landlock file confinement (isolation level %r): a tool can read any file this "
        "process's user can. Use a Linux kernel with Landlock (5.13+) or a container runner.", level.value,
    )


_seccomp_note_done = False


def _note_seccomp_best_effort(level: IsolationLevel) -> None:
    """Warn once per process that without libseccomp the network deny is best effort (the shim
    installs no syscall filter).

    Not on macOS, where the sandbox-exec profile already denies the network.
    """
    global _seccomp_note_done
    if _seccomp_note_done or level is IsolationLevel.SANDBOX_EXEC:
        return
    if ctypes.util.find_library("seccomp"):
        return
    _seccomp_note_done = True
    logger.warning(
        "no libseccomp on this host (isolation level %r): the python tool network deny is best effort, because the "
        "shim installs no syscall filter; egress is bounded only by the platform's other confinement, if any. "
        "Install libseccomp on Linux to enforce it.", level.value,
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


def _output_too_large_error() -> ShimResponse:
    return ShimResponse(
        ok=False,
        error={
            "type": "OutputTooLargeError",
            "message": f"the tool wrote more than {STDOUT_CAP_BYTES >> 20} MiB of output and was killed",
            "traceback": "",
        },
    )


def _response(exit_code: int, stdout: str, stderr: str) -> ShimResponse:
    """What a tool's process that has ended said, or that it died without a word."""
    if exit_code != 0 and not stdout:
        return ShimResponse(
            ok=False,
            error={
                "type": "RunnerError",
                "message": f"the runner exited with code {exit_code}",
                "traceback": stderr[-2000:],
            },
        )
    return parse_response(stdout)


def refusal(kind: str, message: str) -> dict[str, Any]:
    """What the code gets as a ``PrimerError`` of type ``kind``."""
    return {"ok": False, "error": {"type": kind, "message": message}}


async def reply_to(line: bytes, answer: Answer | None) -> bytes:
    """The line to send back for one the tool's process wrote."""
    try:
        call = json.loads(line)
        tool, arguments = call["tool"], call["arguments"]
        good = isinstance(tool, str) and isinstance(arguments, dict)
    except (ValueError, KeyError, TypeError):
        good = False
    if not good:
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
    proc: asyncio.subprocess.Process, request: dict[str, Any], answer: Answer | None, clock: asyncio.Timeout,
) -> tuple[bytes | None, bytes]:
    """Send the request, answer each line of the tool's process, and return what it wrote after the last one and the end
    of its stderr. ``clock`` stands still while primer answers.

    A pipe has no RLIMIT_FSIZE, so an endless line would fill API memory: past :data:`STDOUT_CAP_BYTES` this returns
    ``(None, b"")`` and the caller must kill the group.
    """
    async def send(line: bytes) -> None:
        try:
            proc.stdin.write(line)
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass          # the process is gone; its exit code and output say why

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
            if b"\n" in chunk:      # one call at a time: nothing follows a line before its answer
                line, _, out = out.partition(b"\n")
                await send(await off_the_clock(clock, reply_to(bytes(line), answer)))
        proc.stdin.close()
        stderr = await draining
        await proc.wait()
        return bytes(out), stderr
    finally:
        proc.stdin.close()
        draining.cancel()


class Runner(ABC):
    """Executes one shim request and returns its response."""

    @property
    @abstractmethod
    def isolation_level(self) -> IsolationLevel: ...

    @abstractmethod
    async def run(
        self, request: dict[str, Any], *, timeout_seconds: float, answer: Answer | None = None,
    ) -> ShimResponse:
        """``answer`` is asked for each call the code makes to primer. ``timeout_seconds`` does not count that time."""

    async def aclose(self) -> None:  # noqa: B027 - an optional hook: the default runner holds nothing to release
        """Release the resources the runner holds (the provider's per-workspace cache calls it when it evicts a runner). The default holds none."""


class LocalHardenedRunner(Runner):
    """Subprocess on the host, hardened as far as the platform allows."""

    def __init__(self, env: dict[str, str] | None = None) -> None:
        self._env = dict(env or {})
        self._level = detect_local_isolation()
        _note_seccomp_best_effort(self._level)

    @property
    def isolation_level(self) -> IsolationLevel:
        return self._level

    def _argv(self, scratch: str) -> list[str]:
        base = [sys.executable, "-I", "-S", "-c", SHIM_SOURCE]
        if self._level is IsolationLevel.SANDBOX_EXEC:
            return [hardening.MACOS_SANDBOX_EXEC, "-p", _macos_sandbox_profile(scratch), *base]
        return base

    async def run(
        self, request: dict[str, Any], *, timeout_seconds: float, answer: Answer | None = None,
    ) -> ShimResponse:
        # One scratch dir per call: the tool's cwd, TMPDIR and only writable place. Resolved once here, so these and the
        # sandbox profile name one path even where the temp dir is a symlink (macOS /var).
        with tempfile.TemporaryDirectory(prefix="primer-tool-") as scratch:
            return await self._run_in(os.path.realpath(scratch), request, timeout_seconds, answer)

    async def _run_in(
        self, scratch: str, request: dict[str, Any], timeout_seconds: float, answer: Answer | None,
    ) -> ShimResponse:
        if self._level is IsolationLevel.LANDLOCK:
            request = {**request, "landlock": {
                "read": _landlock_read_paths(), "read_write": [p for p in _LANDLOCK_READ_WRITE if os.path.exists(p)], "scratch": scratch,
            }}
        # Its own session, so a timeout or cancel kills the shim's whole process group; a process the tool
        # detached (setsid) survives.
        proc = await start_to_the_end(asyncio.create_subprocess_exec(
            *self._argv(scratch),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**_BASE_ENV, "TMPDIR": scratch, **self._env},
            cwd=scratch,
            **command_session(),
        ))
        finished = False
        try:
            async with asyncio.timeout(timeout_seconds) as clock:
                stdout, stderr = await _converse(proc, request, answer, clock)
            if stdout is None:
                # Past the cap: the finally below kills the group.
                return _output_too_large_error()
            finished = True
        except TimeoutError:
            # RLIMIT_CPU catches only CPU-bound work: a sleeping tool needs this wall-clock kill (the finally below).
            return _timeout_error()
        finally:
            # Any exit but the shim finishing (timeout, cancel, error): nothing enforces the wall clock any more.
            if not finished:
                await kill_process_group(proc)

        return _response(proc.returncode, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace"))


class SandboxRunner(Runner):
    """Runs the shim in a container, a pod or on a remote machine, through the workspace's sandbox.

    ``level`` names what a sandbox that is not a container enforces (a remote machine's reported confinement, or
    ``unavailable``). The label must never claim more than is true: an unknown level reads ``unavailable``, and no level
    at all reads ``container``.
    """

    def __init__(
        self, sandbox: Any, env: dict[str, str] | None = None, *, level: str | None = None,
    ) -> None:
        self._sandbox = sandbox
        self._env = dict(env or {})
        self._level = level if level is not None else getattr(sandbox, "machine_isolation_level", None)

    @property
    def isolation_level(self) -> IsolationLevel:
        """What the sandbox enforces: the level it carries, ``unavailable`` for one primer does not know, ``container``
        when it carries none.
        """
        if self._level is not None:
            try:
                return IsolationLevel(self._level)
            except ValueError:
                return IsolationLevel.UNAVAILABLE
        return IsolationLevel.CONTAINER

    @property
    def gone(self) -> bool:
        """The sandbox's ``gone`` flag: once set the handle is dead and the provider re-resolves the runner."""
        return bool(getattr(self._sandbox, "gone", False))

    async def aclose(self) -> None:
        """Close the sandbox handle; evicting a GONE runner calls this, or its aiohttp session lives
        as long as the process.
        """
        close = getattr(self._sandbox, "aclose", None)
        if close is not None:
            await close()

    async def run(
        self, request: dict[str, Any], *, timeout_seconds: float, answer: Answer | None = None,
    ) -> ShimResponse:
        # Found on the sandbox's own PATH: an image may have it anywhere.
        command = ["python3", "-I", "-S", "-c", SHIM_SOURCE]
        try:
            result = await self._sandbox.converse(
                command, first=json.dumps(request).encode() + b"\n", answer=lambda line: reply_to(line, answer),
                timeout_seconds=timeout_seconds, env=self._env,
            )
            if result is None:
                result = await self._sandbox.exec(
                    command, env=self._env, timeout_seconds=timeout_seconds,
                    stdin=json.dumps({**request, "no_calls": _TOO_OLD}).encode(),
                    # A tool call does not write the workspace tree, so it must not
                    # serialise against writers.
                    access="read",
                )
        except TimeoutError:
            return _timeout_error()
        except OutputTooLargeError:
            return _output_too_large_error()
        return _response(result.exit_code, result.stdout, result.stderr)
