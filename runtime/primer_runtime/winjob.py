"""Running commands on Windows: Git's ``sh`` instead of ``/bin/sh``, and a job object where Unix has a process group.

A job holds a process and the programs it starts, also a grandchild whose parent has ended. Ending the job ends them
all. What Windows itself starts for a process (through WMI, the task scheduler or a service) is not in it. Used on
Windows only.
"""

from __future__ import annotations

import atexit
import ctypes
import functools
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import tempfile
from ctypes import wintypes

from primer_runtime.ops import OpError
from primer_runtime.paths import to_wire
from primer_runtime.protocol import ErrorCode

# Suspended until it is in its job, so nothing it starts can be outside it. Its own group, and no window.
CREATION_FLAGS = 0x00000004 | 0x00000200 | 0x08000000

_NO_GIT = "Git for Windows is not installed on this machine (https://gitforwindows.org)"
_GIT_SILENT = "Git for Windows did not answer in time, so the command was not started; try it again"
_GIT_ANSWERS_S = 10

_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_SUSPEND_RESUME = 0x0800
_BASIC_ACCOUNTING = 1
_EXTENDED_LIMITS = 9
_KILL_ON_JOB_CLOSE = 0x2000


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("per_process_user_time", wintypes.LARGE_INTEGER),
        ("per_job_user_time", wintypes.LARGE_INTEGER),
        ("limit_flags", wintypes.DWORD),
        ("minimum_working_set", ctypes.c_size_t),
        ("maximum_working_set", ctypes.c_size_t),
        ("active_process_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority_class", wintypes.DWORD),
        ("scheduling_class", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic", _BasicLimits),
        ("io", ctypes.c_ulonglong * 6),
        ("process_memory_limit", ctypes.c_size_t),
        ("job_memory_limit", ctypes.c_size_t),
        ("peak_process_memory", ctypes.c_size_t),
        ("peak_job_memory", ctypes.c_size_t),
    ]


class _Accounting(ctypes.Structure):
    _fields_ = [
        ("total_user_time", wintypes.LARGE_INTEGER),
        ("total_kernel_time", wintypes.LARGE_INTEGER),
        ("period_user_time", wintypes.LARGE_INTEGER),
        ("period_kernel_time", wintypes.LARGE_INTEGER),
        ("page_faults", wintypes.DWORD),
        ("total_processes", wintypes.DWORD),
        ("active_processes", wintypes.DWORD),
        ("terminated_processes", wintypes.DWORD),
    ]


@functools.cache
def _kernel32() -> ctypes.WinDLL:
    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, dword, pointer = wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p
    for name, restype, argtypes in (
        ("CreateJobObjectW", handle, [pointer, wintypes.LPCWSTR]),
        ("SetInformationJobObject", wintypes.BOOL, [handle, ctypes.c_int, pointer, dword]),
        ("QueryInformationJobObject", wintypes.BOOL, [handle, ctypes.c_int, pointer, dword, pointer]),
        ("AssignProcessToJobObject", wintypes.BOOL, [handle, handle]),
        ("TerminateJobObject", wintypes.BOOL, [handle, wintypes.UINT]),
        ("OpenProcess", handle, [dword, wintypes.BOOL, dword]),
        ("CloseHandle", wintypes.BOOL, [handle]),
    ):
        function = getattr(dll, name)
        function.restype, function.argtypes = restype, argtypes
    return dll


def _check(result: int | None) -> int:
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


def _open(pid: int, rights: int) -> int:
    return _check(_kernel32().OpenProcess(rights, False, pid))


class Job:
    """One job object. With *kill_on_close* its processes end when its last handle closes, so also when this process
    ends in any way."""

    def __init__(self, *, kill_on_close: bool) -> None:
        self._handle: int | None = _check(_kernel32().CreateJobObjectW(None, None))
        if kill_on_close:
            limits = _ExtendedLimits()
            limits.basic.limit_flags = _KILL_ON_JOB_CLOSE
            _check(
                _kernel32().SetInformationJobObject(
                    self._handle, _EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)
                )
            )

    def add(self, pid: int) -> None:
        process = _open(pid, _PROCESS_TERMINATE | _PROCESS_SET_QUOTA)
        try:
            _check(_kernel32().AssignProcessToJobObject(self._handle, process))
        finally:
            _kernel32().CloseHandle(process)

    def terminate(self) -> None:
        """End every process in the job."""
        _check(_kernel32().TerminateJobObject(self._handle, 1))

    def active(self) -> int:
        """How many processes are still in the job."""
        counted = _Accounting()
        _check(
            _kernel32().QueryInformationJobObject(
                self._handle, _BASIC_ACCOUNTING, ctypes.byref(counted), ctypes.sizeof(counted), None
            )
        )
        return counted.active_processes

    def close(self) -> None:
        if self._handle is not None:
            _kernel32().CloseHandle(self._handle)
            self._handle = None


def resume(pid: int) -> None:
    """Let a process that was started suspended run."""
    # NtResumeProcess is not documented by Microsoft, but long in use (psutil); the documented way walks every thread.
    process = _open(pid, _PROCESS_SUSPEND_RESUME)
    try:
        status = ctypes.WinDLL("ntdll").NtResumeProcess(wintypes.HANDLE(process))
        if status:
            raise OSError(f"NtResumeProcess failed with status {status & 0xFFFFFFFF:#010x}")
    finally:
        _kernel32().CloseHandle(process)


def find_sh() -> str | None:
    """``<Git for Windows>\\bin\\sh.exe``, found from the ``git`` on the path; None without Git for Windows.

    Never looked up as ``sh`` or ``bash`` on the path: the ``bash.exe`` of System32 is WSL.
    """
    git = shutil.which("git")
    return None if git is None else _sh_of(git)


@functools.cache
def _sh_of(git: str) -> str | None:
    # The answer goes into a file: git.exe may only start the real git, which would hold a pipe open past the limit.
    with tempfile.TemporaryFile() as answer:
        try:
            # Never the runtime's own input: while its parent pipe is being read, a child that got it may not start.
            subprocess.run(
                [git, "--exec-path"],
                stdin=subprocess.DEVNULL,
                stdout=answer,
                stderr=subprocess.DEVNULL,
                timeout=_GIT_ANSWERS_S,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise OpError(ErrorCode.ETIMEDOUT, _GIT_SILENT) from exc  # a raise is not cached: asked again next time
        answer.seek(0)
        exec_path = answer.read().decode(errors="replace").strip()  # UTF-8, as git writes it
    if not exec_path:
        return None
    sh = pathlib.Path(exec_path).parents[2] / "bin" / "sh.exe"  # <Git>/<toolchain>/libexec/git-core
    return str(sh) if sh.is_file() else None


@functools.cache
def _python3_folder() -> str:
    """A folder holding ``python3``, the Python this runtime runs on: Windows' own ``python3`` only opens the store."""
    folder = tempfile.mkdtemp(prefix="primer-python3-")
    atexit.register(shutil.rmtree, folder, ignore_errors=True)
    script = f'#!/bin/sh\nexec {shlex.quote(to_wire(sys.executable))} "$@"\n'
    pathlib.Path(folder, "python3").write_bytes(script.encode())
    return folder


def _environment(extra: dict[str, str] | None) -> dict[str, str]:
    """The runtime's environment overlaid with *extra*, with ``python3`` on the path and UTF-8 from Python."""
    extra = extra or {}
    given = {name.upper() for name in extra}  # one of two spellings of PATH is dropped: python3 must be in the other
    inherited = {"PYTHONUTF8": "1", **os.environ}
    env = {name: value for name, value in inherited.items() if name.upper() not in given}
    env.update(extra)
    path = next((name for name in env if name.upper() == "PATH"), "PATH")
    env[path] = os.pathsep.join(filter(None, [_python3_folder(), env.get(path)]))
    return env


def shell_command(cmd: list[str], extra: dict[str, str] | None) -> tuple[list[str], dict[str, str]]:
    """The argument list and environment that run *cmd* through Git's ``sh``.

    The command travels in an environment variable: on the command line Git's programs read quotes their own way, and an
    argument arrives changed.
    """
    sh = find_sh()
    if sh is None:
        raise OpError(ErrorCode.EUNSUPPORTED, _NO_GIT)
    # One variable however long: a process being started takes more than the 32767 characters Windows documents.
    script = 'eval "unset _PRIMER_COMMAND; $_PRIMER_COMMAND"'
    return [sh, "-c", script], {**_environment(extra), "_PRIMER_COMMAND": "exec " + shlex.join(cmd)}
